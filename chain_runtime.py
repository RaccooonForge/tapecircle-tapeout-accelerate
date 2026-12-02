"""Configured EVM reads and unsigned transfer preparation; never signs/broadcasts.

Only operator-registered contracts/RPCs are used. Client input cannot select a
URL, ABI selector, spender or arbitrary calldata. No local sandbox balance is
consulted, and an RPC failure never becomes an eligible/zero-balance result.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
from functools import wraps
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request

UINT_MAX = 2**256 - 1
SELECTORS = {
    'balance': '70a08231', 'owner': '6352211e', 'decimals': '313ce567',
    'totalSupply': '18160ddd',
    'balance1155': '00fdd58e', 'supports': '01ffc9a7',
    'transfer20': 'a9059cbb', 'transfer721': '42842e0e', 'transfer1155': 'f242432a',
}
# Earlier releases reject these operators before reading holdings, so a rollback
# cannot silently apply only the first two conditions of a combined rule.
ASSET_OPERATORS = {'ASSET_AND': 'AND', 'ASSET_OR': 'OR'}
ANY_CHAIN_OPERATOR = 'ANY_CHAIN'
ADMISSION_CHAIN_IDS = (196, 56)
LOGIN_NFT_CHAIN_ID = 196
READ_METHODS = frozenset(('eth_chainId', 'eth_blockNumber', 'eth_getBlockByNumber',
    'eth_getCode', 'eth_getStorageAt', 'eth_call', 'eth_estimateGas', 'eth_gasPrice', 'eth_getBalance',
    'eth_getTransactionByHash', 'eth_getTransactionReceipt','eth_getTransactionCount'))
_single_rpc_workers = ThreadPoolExecutor(max_workers=8, thread_name_prefix='asset-rpc')


def bounded_rpc_operation(callback):
    """A bad/slow RPC cannot multiply its timeout by every wallet/asset call."""
    @wraps(callback)
    def wrapped(self, *args, **kwargs):
        runtime = getattr(self, 'runtime', self)
        previous = getattr(runtime._context, 'deadline', None)
        runtime._context.deadline = min(previous, time.monotonic() + 20) if previous else time.monotonic() + 20
        try:
            return callback(self, *args, **kwargs)
        finally:
            runtime._context.deadline = previous
    return wrapped


class ChainError(Exception):
    def __init__(self, message, code='chain_unavailable', status=503, *, revert_data=None):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status
        self.revert_data = revert_data


def error(message, code='invalid_chain_request', status=400):
    raise ChainError(message, code, status)


def fields(value, allowed):
    if not isinstance(value, dict) or set(value) - set(allowed):
        error('链请求含不支持的字段')


def address(value):
    if not isinstance(value, str) or not re.fullmatch(r'0x[0-9a-fA-F]{40}', value) or int(value[2:], 16) == 0:
        error('钱包或合约地址无效', 'invalid_address')
    return value.lower()


def number(value, *, positive=False):
    if not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]{0,77}', value):
        error('数量与 token ID 必须是规范十进制整数字符串', 'invalid_quantity')
    result = int(value)
    if result > UINT_MAX or (positive and result == 0):
        error('数量超出 uint256 范围', 'invalid_quantity')
    return result


def uint_word(value):
    return format(value, '064x')


def address_word(value):
    return '0' * 24 + address(value)[2:]


def hex_quantity(value):
    if not isinstance(value, str) or not re.fullmatch(r'0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,63})', value):
        error('RPC 返回非规范数量', 'invalid_rpc_response', 503)
    return int(value, 16)


def abi_uint(value):
    if not isinstance(value, str) or not re.fullmatch(r'0x[0-9a-fA-F]{64}', value):
        error('合约未返回规范 ABI 数值', 'invalid_contract_response', 503)
    return int(value[2:], 16)


def abi_address(value):
    if not isinstance(value, str) or not re.fullmatch(r'0x0{24}[0-9a-fA-F]{40}', value):
        error('合约未返回规范 ABI 地址', 'invalid_contract_response', 503)
    return address('0x' + value[-40:])


def exact_units(value, decimals):
    if not isinstance(value, str) or len(value) > 116 or not re.fullmatch(r'(?:0|[1-9][0-9]*)(?:\.[0-9]+)?', value):
        error('持仓数量必须使用精确十进制字符串', 'invalid_quantity')
    whole, _, fraction = value.partition('.')
    if len(fraction) > decimals:
        error('数量超过代币实际精度', 'invalid_quantity')
    result = int(whole) * 10**decimals + int(fraction.ljust(decimals, '0') or '0')
    if result > UINT_MAX:
        error('数量超出 uint256 范围', 'invalid_quantity')
    return result


def display_units(value, decimals):
    if decimals == 0:
        return str(value)
    whole, fraction = divmod(value, 10**decimals)
    tail = str(fraction).rjust(decimals, '0').rstrip('0')
    return str(whole) + ('.' + tail if tail else '')


@dataclass(frozen=True)
class Network:
    chain_id: int
    name: str
    rpc_url: str
    confirmations: int = 12


@dataclass(frozen=True)
class Asset:
    asset_id: str
    chain_id: int
    contract: str
    standard: str
    name: str
    symbol: str
    decimals: int | None = None
    token_ids: tuple = ()
    custom_gate: bool = False


CIRCUIT_PUNK_XLAYER = Asset('circuit-punk-xlayer', 196, '0xb5ac1dddc158a639d4499aad2d8f393989d4bd34',
                           'erc721', 'Circuit Punk', 'CPUNK')
EMBERWORLD_PASS_XLAYER = Asset('emberworld-pass-xlayer', 196, '0xe326b8fabc5082b4c29ac9d865505724f46323fa',
                            'erc721', 'EmberWorld Pass', 'EWP')
DM_XLAYER_NFTS = (
    Asset('tapeout-rig-xlayer', 196, '0x9cfc959cd42b2e1d39a0d850c528210e818ae520', 'erc721',
          'BEM 矿机跨链凭证 · TapeOut Rig', 'RIG'),
    CIRCUIT_PUNK_XLAYER,
)
DM_MINER_NAMES = {'tapeout-circuits-bnb': 'BEM 矿机电路 · TapeOut',
                  'behemoth-circuits-bnb': 'BEM 矿机电路 · Behemoth',
                  'refbench-circuits-bnb': 'BEM 矿机电路 · RefBench'}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ChainError('RPC 重定向被拒绝', 'rpc_redirect_refused', 503)


def load_config(path=None):
    path = path or os.environ.get('TAPECIRCLE_CHAIN_CONFIG')
    if not path:
        return {'version': 1, 'chains': [], 'assets': []}
    try:
        data = Path(path).read_bytes()
        if len(data) > 65536:
            raise ValueError('oversize')
        return json.loads(data)
    except (OSError, ValueError, TypeError):
        error('链配置无法读取；请检查服务端配置文件', 'invalid_chain_configuration', 503)


class ChainRuntime:
    def __init__(self, config=None, *, config_path=None, transport=None, now=time.time):
        self.now = now
        self.transport = transport
        self.networks, self.assets = {}, {}
        self._batch_retry_at = {}
        self._sequence, self._lock, self._context = 0, threading.Lock(), threading.local()
        cfg = load_config(config_path) if config is None else config
        try:
            self._configure(cfg)
        except ChainError as exc:
            raise ChainError('链配置无效：' + exc.message, 'invalid_chain_configuration', 503) from None
        except (TypeError, ValueError):
            raise ChainError('链配置结构无效', 'invalid_chain_configuration', 503) from None

    def _configure(self, cfg):
        fields(cfg, {'version', 'chains', 'assets'})
        if cfg.get('version') != 1 or not isinstance(cfg.get('chains'), list) or not isinstance(cfg.get('assets'), list):
            error('需要 version=1、chains 和 assets 数组')
        if len(cfg['chains']) > 16 or len(cfg['assets']) > 32:
            error('最多配置 16 个 EVM 网络与 32 个资产系列')
        for row in cfg['chains']:
            fields(row, {'chainId', 'name', 'rpcUrlEnv', 'confirmations'})
            cid, name = row.get('chainId'), row.get('name')
            env, confirmations = row.get('rpcUrlEnv'), row.get('confirmations', 12)
            if type(cid) is not int or cid < 1 or cid > 2_147_483_647 or cid in self.networks:
                error('chainId 无效或重复')
            if not isinstance(name, str) or not 1 <= len(name) <= 80:
                error('网络名称无效')
            if not isinstance(env, str) or not re.fullmatch(r'TAPECIRCLE_RPC_[A-Z0-9_]{1,60}', env):
                error('RPC 只能读取 TAPECIRCLE_RPC_ 前缀的环境变量')
            url = os.environ.get(env, '')
            parsed = urlsplit(url)
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
                error('RPC 环境变量必须是 HTTPS URL，不能包含用户密码或片段')
            if type(confirmations) is not int or not 1 <= confirmations <= 256:
                error('confirmations 必须在 1..256')
            self.networks[cid] = Network(cid, name, url, confirmations)
        for row in cfg['assets']:
            fields(row, {'id', 'chainId', 'contract', 'standard', 'name', 'symbol', 'decimals', 'tokenIds'})
            aid, cid, standard = row.get('id'), row.get('chainId'), row.get('standard')
            if not isinstance(aid, str) or not re.fullmatch(r'[a-z][a-z0-9-]{0,63}', aid) or aid in self.assets:
                error('资产 ID 无效或重复')
            if type(cid) is not int or cid not in self.networks or standard not in {'erc20', 'erc721', 'erc1155'}:
                error('资产链或标准无效')
            name, symbol = row.get('name'), row.get('symbol', '')
            decimals = row.get('decimals')
            token_ids = row.get('tokenIds', [])
            if not isinstance(name, str) or not 1 <= len(name) <= 100 or not isinstance(symbol, str) or len(symbol) > 20:
                error('资产名称或符号无效')
            if decimals is not None and (type(decimals) is not int or not 0 <= decimals <= 36 or standard != 'erc20'):
                error('decimals 仅用于 ERC20，范围为 0..36')
            if not isinstance(token_ids, list) or len(token_ids) > 32 or (token_ids and standard != 'erc1155'):
                error('tokenIds 仅用于 ERC1155，最多 32 项')
            tokens = tuple(str(number(token)) for token in token_ids)
            if len(set(tokens)) != len(tokens):
                error('tokenIds 重复')
            self.assets[aid] = Asset(aid, cid, address(row.get('contract')), standard, name, symbol, decimals, tokens)
        unique = {(a.chain_id, a.contract) for a in self.assets.values()}
        if len(unique) != len(self.assets):
            error('同一链的合约只能登记一次，避免重复持仓统计')

    def rpc(self, chain, method, params):
        if method not in READ_METHODS:
            error('禁止签名或广播 RPC', 'rpc_method_forbidden', 403)
        deadline = getattr(self._context, 'deadline', None)
        remaining = deadline - time.monotonic() if deadline is not None else 8
        if remaining <= 0:
            error('链节点读取超过总时间上限，请稍后重试', 'chain_timeout', 503)
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
        request = {'jsonrpc': '2.0', 'id': sequence, 'method': method, 'params': params}
        try:
            if self.transport:
                reply = self.transport(chain, request)
            else:
                opener = build_opener(ProxyHandler({}), NoRedirect())
                payload = json.dumps(request, separators=(',', ':')).encode('utf8')
                query = Request(chain.rpc_url, data=payload, headers={'Content-Type': 'application/json', 'Accept': 'application/json', 'User-Agent': 'TapeCircle/chain-read-1'})
                limit = 8 * 1024 * 1024 if method == 'eth_getBlockByNumber' and len(params) == 2 and params[1] is True else 262144
                with opener.open(query, timeout=min(8, remaining)) as response:
                    raw = response.read(limit + 1)
                if len(raw) > limit:
                    error('RPC 响应超过大小上限', 'invalid_rpc_response', 503)
                reply = json.loads(raw)
        except ChainError:
            raise
        except (OSError, HTTPError, URLError, ValueError, TimeoutError):
            # Never include RPC URL, API key, request body or raw upstream error.
            error('链节点当前不可用，请稍后重试；未使用演示数据替代', 'chain_unavailable', 503)
        if not isinstance(reply, dict) or reply.get('jsonrpc') != '2.0' or reply.get('id') != sequence:
            error('RPC 响应上下文不符', 'invalid_rpc_response', 503)
        if 'error' in reply:
            revert_data = None
            failure = reply['error']
            if (method == 'eth_call' and isinstance(failure, dict)
                    and failure.get('code') in (3, -32000, -32015)
                    and str(failure.get('message','')).strip().lower() == 'execution reverted'):
                data = failure.get('data', '0x')
                if isinstance(data, str) and re.fullmatch(r'0x(?:[0-9a-fA-F]{2}){0,128}', data):
                    revert_data = data.lower()
            raise ChainError('链读取或交易模拟被节点拒绝', 'rpc_call_failed', 503, revert_data=revert_data)
        if 'result' not in reply:
            error('RPC 未返回结果', 'invalid_rpc_response', 503)
        return reply['result']

    def rpc_many(self, chain, calls, *, errors_as_values=False):
        if any(method not in READ_METHODS for method,_ in calls):
            error('禁止签名或广播 RPC','rpc_method_forbidden',403)

        def single(call):
            try:
                return self.rpc(chain,*call)
            except ChainError as exc:
                if errors_as_values:
                    return exc
                raise

        def single_reads(batch):
            if len(batch) < 2:
                return [single(call) for call in batch]
            deadline = getattr(self._context, 'deadline', None) or time.monotonic()+8

            def read(call):
                prior = getattr(self._context, 'deadline', None)
                self._context.deadline = deadline
                try:
                    return single(call)
                finally:
                    self._context.deadline = prior

            values = []
            for offset in range(0, len(batch), 4):
                values.extend(_single_rpc_workers.map(read, batch[offset:offset+4]))
            return values

        if self.transport:
            return [single(call) for call in calls]
        if self._batch_retry_at.get(chain.chain_id,0)>time.monotonic():
            return single_reads(calls)
        results = []
        for offset in range(0,len(calls),16):
            batch = calls[offset:offset+16]
            if len(batch)==1:
                results.append(single(batch[0]))
                continue
            deadline = getattr(self._context,'deadline',None)
            remaining = deadline-time.monotonic() if deadline is not None else 8
            if remaining<=0:
                error('链节点读取超过总时间上限，请稍后重试','chain_timeout',503)
            with self._lock:
                sequence = self._sequence
                self._sequence += len(batch)
            requests = [{'jsonrpc':'2.0','id':sequence+i+1,'method':method,'params':params}
                        for i,(method,params) in enumerate(batch)]
            payload = json.dumps(requests,separators=(',',':')).encode('utf8')
            query = Request(chain.rpc_url,data=payload,headers={'Content-Type':'application/json',
                            'Accept':'application/json','User-Agent':'TapeCircle/chain-read-1'})
            try:
                with build_opener(ProxyHandler({}),NoRedirect()).open(query,timeout=min(8,remaining)) as response:
                    raw = response.read(2_097_153)
                if len(raw)>2_097_152:
                    error('RPC 响应超过大小上限','invalid_rpc_response',503)
                reply = json.loads(raw)
            except HTTPError as exc:
                if exc.code not in (400,405,413,415,422):
                    error('链节点当前不可用，请稍后重试','chain_unavailable',503)
                reply = None
            except (OSError,URLError,ValueError,TimeoutError):
                error('链节点当前不可用，请稍后重试','chain_unavailable',503)
            if reply is None or isinstance(reply,dict) and 'error' in reply:
                self._batch_retry_at[chain.chain_id] = time.monotonic()+120
                return results+single_reads(calls[offset:])
            expected = {item['id'] for item in requests}
            if (not isinstance(reply,list) or len(reply)!=len(batch) or
                any(not isinstance(item,dict) or item.get('jsonrpc')!='2.0' or type(item.get('id')) is not int for item in reply) or
                {item['id'] for item in reply}!=expected):
                error('RPC 响应上下文不符','invalid_rpc_response',503)
            ordered = sorted(reply,key=lambda value:value['id'])
            unavailable = []
            for index, (item, (method, _)) in enumerate(zip(ordered, batch)):
                failure = item.get('error')
                if (isinstance(failure,dict) and failure.get('code') == -32002 and
                        str(failure.get('message','')).strip().lower().rstrip('.') ==
                        f'the resource {method.lower()} is not available'):
                    unavailable.append(index)
            # Some gateways permit these RPC methods individually but deny them in arrays.
            # Retry only those declared unsupported. An upstream limit or call revert stays a failure.
            retried = {}
            if unavailable:
                self._batch_retry_at[chain.chain_id] = time.monotonic()+120
                retried = dict(zip(unavailable, single_reads([batch[index] for index in unavailable])))
            for index, item in enumerate(ordered):
                if index in retried:
                    results.append(retried[index])
                    continue
                if 'error' in item:
                    exc = ChainError('链读取被节点拒绝','rpc_call_failed',503)
                    if not errors_as_values:
                        raise exc
                    results.append(exc)
                elif 'result' in item:
                    results.append(item['result'])
                else:
                    error('RPC 未返回结果','invalid_rpc_response',503)
            if unavailable:
                return results+single_reads(calls[offset+len(batch):])
        return results

    def chain(self, cid):
        if type(cid) is not int or cid not in self.networks:
            error('所选网络尚未配置', 'chain_not_configured', 503)
        return self.networks[cid]

    def asset(self, aid):
        if not isinstance(aid, str) or aid not in self.assets:
            error('所选真实资产尚未登记', 'asset_not_configured', 404)
        return self.assets[aid]

    def transfer_assets(self, *, dm=False):
        assets = dict(self.assets)
        registered = {(item.chain_id, item.contract) for item in assets.values()}
        for item in (*DM_XLAYER_NFTS, EMBERWORLD_PASS_XLAYER) if dm else (CIRCUIT_PUNK_XLAYER, EMBERWORLD_PASS_XLAYER):
            if item.chain_id in self.networks and (item.chain_id, item.contract) not in registered:
                assets.setdefault(item.asset_id, item)
        return assets

    def transfer_asset(self, aid, *, dm=False):
        asset = self.transfer_assets(dm=dm).get(aid) if isinstance(aid, str) else None
        if asset is None:
            error('所选真实资产尚未登记', 'asset_not_configured', 404)
        return asset

    def begin(self, chain, *, latest=False):
        if hex_quantity(self.rpc(chain, 'eth_chainId', [])) != chain.chain_id:
            error('RPC 所在网络与配置不符，已拒绝读取', 'rpc_chain_mismatch', 503)
        height = hex_quantity(self.rpc(chain, 'eth_blockNumber', []))
        number_ = height if latest else max(0, height - chain.confirmations + 1)
        block = self.rpc(chain, 'eth_getBlockByNumber', [hex(number_), False])
        self.validate_block(block, number_)
        return {'number': number_, 'tag': hex(number_), 'hash': block['hash'], 'headNumber': height}

    def validate_block(self, block, height):
        if not isinstance(block, dict) or not re.fullmatch(r'0x[0-9a-fA-F]{64}', block.get('hash', '')) or hex_quantity(block.get('number')) != height:
            error('RPC 区块结果无效', 'invalid_rpc_response', 503)

    def finish(self, chain, snapshot):
        block = self.rpc(chain, 'eth_getBlockByNumber', [snapshot['tag'], False])
        self.validate_block(block, snapshot['number'])
        if block['hash'].lower() != snapshot['hash'].lower():
            error('读取期间发生区块重组，请重新读取', 'chain_reorganized', 409)

    def call(self, chain, contract, data, snapshot, sender=None, *, gas=None):
        tx = {'to': contract, 'data': '0x' + data}
        if sender:
            tx['from'] = sender
        if gas is not None:
            tx['gas'] = hex(gas)
        return self.rpc(chain, 'eth_call', [tx, snapshot['tag']])

    def read_asset(self, asset, data, snapshot):
        chain = self.chain(asset.chain_id)
        if asset.custom_gate:
            return self.call(chain, asset.contract, data, snapshot, gas=300_000)
        return self.call(chain, asset.contract, data, snapshot)

    def inspect(self, asset, snapshot):
        chain = self.chain(asset.chain_id)
        code = self.rpc(chain, 'eth_getCode', [asset.contract, snapshot['tag']])
        if not isinstance(code, str) or not re.fullmatch(r'0x(?:[0-9a-fA-F]{2})+', code):
            error('登记地址没有可读取合约代码', 'contract_not_found', 503)
        if asset.standard == 'erc20':
            decimals = abi_uint(self.read_asset(asset, SELECTORS['decimals'], snapshot))
            if decimals > 36 or (asset.decimals is not None and decimals != asset.decimals):
                error('代币实际精度与登记值不符或超出支持范围', 'asset_decimals_mismatch', 503)
            if asset.custom_gate:
                abi_uint(self.read_asset(asset, SELECTORS['totalSupply'], snapshot))
            return decimals
        # Full ERC165 detection includes the required invalid-interface check.
        for interface, expected in [('01ffc9a7', 1), ('ffffffff', 0), ('80ac58cd' if asset.standard == 'erc721' else 'd9b67a26', 1)]:
            result = abi_uint(self.read_asset(asset, SELECTORS['supports'] + interface.ljust(64, '0'), snapshot))
            if result != expected:
                error('合约未通过所登记 NFT 标准接口检查', 'asset_standard_mismatch', 503)
        return 0

    def balance(self, asset, wallet, snapshot, token_id=None):
        chain = self.chain(asset.chain_id)
        if asset.standard == 'erc721' and token_id is not None:
            owner = abi_address(self.call(chain, asset.contract, SELECTORS['owner'] + uint_word(number(token_id)), snapshot))
            return int(owner == wallet)
        if asset.standard == 'erc1155':
            if token_id is None:
                error('ERC1155 读取需要 tokenId', 'token_id_required')
            data = SELECTORS['balance1155'] + address_word(wallet) + uint_word(number(token_id))
        else:
            data = SELECTORS['balance'] + address_word(wallet)
        return abi_uint(self.read_asset(asset, data, snapshot))

    def public_asset(self, asset):
        return {'id': asset.asset_id, 'chainId': asset.chain_id, 'contract': asset.contract,
            'standard': asset.standard, 'name': asset.name, 'symbol': asset.symbol,
            'expectedDecimals': asset.decimals, 'tokenIds': list(asset.token_ids)}

    def status(self):
        return {'enabled': bool(self.assets), 'mode': 'configured-evm-read', 'allChainsSupported': False,
            'balancesAreOnChain': True, 'serverSigning': False, 'serverBroadcasting': False,
            'transferPreparation': bool(self.assets), 'marketSettlement': False, 'miningClaim': False,
            'chainPackets': False, 'admissionEnforcement': False,
            'chains': [{'chainId': x.chain_id, 'name': x.name, 'confirmations': x.confirmations} for x in self.networks.values()],
            'assets': [self.public_asset(x) for x in self.assets.values()],
            'reason': '' if self.assets else '尚未配置真实网络 RPC 与资产合约；本地演示数据不会替代链读取'}

    @bounded_rpc_operation
    def holdings(self, wallets, asset_id=None, *, admission_nft_chain=None):
        if admission_nft_chain is None:
            assets = [self.asset(asset_id)] if asset_id else list(self.assets.values())
        else:
            collections = {}
            for asset in self.transfer_assets(dm=True).values():
                if asset.chain_id == admission_nft_chain and asset.standard == 'erc721':
                    collections.setdefault(asset.contract, asset)
            assets = list(collections.values())
            if not wallets or not assets:
                return {'assets': []}
        if not assets:
            error('真实链资产尚未配置', 'chain_not_configured', 503)
        read_count = sum(len({w['address'].lower() for w in wallets if w['chainId'] == a.chain_id}) *
            (len(a.token_ids) if a.standard == 'erc1155' else 1) for a in assets)
        if read_count > 64:
            error('本次资产读取范围过大，请选择单个资产系列', 'chain_query_too_large')
        snapshots, rows = {}, []
        for asset in assets:
            chain = self.chain(asset.chain_id)
            if chain.chain_id not in snapshots:
                snapshots[chain.chain_id] = self.begin(chain)
            snapshot = snapshots[chain.chain_id]
            decimals = self.inspect(asset, snapshot)
            owners = sorted(set(address(w['address']) for w in wallets if w['chainId'] == asset.chain_id))
            ids = asset.token_ids if asset.standard == 'erc1155' else (None,)
            if not ids:
                rows.append({**self.public_asset(asset), 'decimals': decimals, 'balances': [], 'requiresTokenIds': True})
                continue
            balances = []
            for token_id in ids:
                per_wallet = [{'address': owner, 'raw': str(self.balance(asset, owner, snapshot, token_id))} for owner in owners]
                total = sum(int(w['raw']) for w in per_wallet)
                balances.append({'tokenId': token_id, 'raw': str(total), 'amount': display_units(total, decimals), 'wallets': per_wallet})
            rows.append({**self.public_asset(asset), 'decimals': decimals, 'balances': balances, 'requiresTokenIds': False})
        for cid, snapshot in snapshots.items():
            self.finish(self.chain(cid), snapshot)
        return {'mode': 'onchain-read', 'source': 'configured-rpc', 'assets': rows,
            'blocks': [{'chainId': cid, 'number': s['number'], 'hash': s['hash'], 'headNumber': s['headNumber']} for cid, s in snapshots.items()],
            'checkedAt': self.timestamp(), 'localLedgerUsed': False}

    @bounded_rpc_operation
    def eligibility(self, wallets, body):
        fields(body, {'operator', 'criteria'})
        operator, criteria = body.get('operator', 'AND'), body.get('criteria')
        if operator not in {'AND', 'OR'} or not isinstance(criteria, list) or not 1 <= len(criteria) <= 8:
            error('持仓规则需包含 1..8 个条件及 AND / OR')
        snapshots, results = {}, []
        for criterion in criteria:
            fields(criterion, {'assetId', 'minBalance', 'tokenId'})
            asset = self.asset(criterion.get('assetId'))
            chain = self.chain(asset.chain_id)
            if chain.chain_id not in snapshots:
                snapshots[chain.chain_id] = self.begin(chain)
            snapshot = snapshots[chain.chain_id]
            decimals = self.inspect(asset, snapshot)
            threshold = exact_units(criterion.get('minBalance'), decimals)
            if threshold == 0:
                error('持仓条件数量必须大于零', 'invalid_quantity')
            token_id = criterion.get('tokenId')
            if token_id is not None:
                token_id = str(number(token_id))
            if asset.standard == 'erc20' and token_id is not None:
                error('ERC20 条件不使用 tokenId')
            owners = sorted(set(address(w['address']) for w in wallets if w['chainId'] == asset.chain_id))
            if not owners:
                error('请先关联所选链的钱包，未用本地余额代替', 'linked_wallet_required', 409)
            actual = sum(self.balance(asset, owner, snapshot, token_id) for owner in owners)
            results.append({'assetId': asset.asset_id, 'chainId': asset.chain_id, 'tokenId': token_id,
                'required': display_units(threshold, decimals), 'actual': display_units(actual, decimals), 'passed': actual >= threshold})
        for cid, snapshot in snapshots.items():
            self.finish(self.chain(cid), snapshot)
        eligible = all(r['passed'] for r in results) if operator == 'AND' else any(r['passed'] for r in results)
        return {'eligible': eligible, 'operator': operator, 'criteria': results, 'source': 'configured-rpc',
            'blocks': [{'chainId': cid, 'number': s['number'], 'hash': s['hash']} for cid, s in snapshots.items()],
            'checkedAt': self.timestamp(), 'admissionEnforced': False, 'localLedgerUsed': False}

    @bounded_rpc_operation
    def prepare_transfer(self, wallets, body, *, dm=False):
        fields(body, {'assetId', 'from', 'to', 'tokenId', 'amount'})
        asset = self.transfer_asset(body.get('assetId'), dm=dm)
        sender, recipient = address(body.get('from')), address(body.get('to'))
        if sender == recipient:
            error('接收地址不能与发送地址相同', 'invalid_recipient')
        if not any(w['address'].lower() == sender and w['chainId'] == asset.chain_id for w in wallets):
            error('发送钱包未关联当前账号及所选链', 'linked_wallet_required', 403)
        chain = self.chain(asset.chain_id)
        snapshot = self.begin(chain, latest=True)
        decimals = self.inspect(asset, snapshot)
        token_id = body.get('tokenId')
        if asset.standard == 'erc20':
            if token_id is not None:
                error('ERC20 转移不使用 tokenId')
            amount = exact_units(body.get('amount'), decimals)
            data = SELECTORS['transfer20'] + address_word(recipient) + uint_word(amount)
        else:
            token_id = str(number(token_id))
            amount = number(body.get('amount', '1'), positive=True)
            if asset.standard == 'erc721':
                if amount != 1:
                    error('ERC721 转移数量必须为 1', 'invalid_quantity')
                data = SELECTORS['transfer721'] + address_word(sender) + address_word(recipient) + uint_word(number(token_id))
            else:
                data = SELECTORS['transfer1155'] + address_word(sender) + address_word(recipient) + uint_word(number(token_id)) + uint_word(amount) + uint_word(160) + uint_word(0)
        if amount == 0:
            error('转移数量必须大于零', 'invalid_quantity')
        balance = self.balance(asset, sender, snapshot, token_id)
        if balance < amount:
            error('已确认区块的持仓不足，未准备交易', 'insufficient_onchain_balance', 409)
        transaction = {'from': sender, 'to': asset.contract, 'data': '0x' + data, 'value': '0x0'}
        simulated = self.rpc(chain, 'eth_call', [transaction, snapshot['tag']])
        if asset.standard == 'erc20':
            if abi_uint(simulated) != 1:
                error('ERC20 转移模拟返回 false，已拒绝交易', 'transfer_simulation_failed', 409)
        elif simulated != '0x':
            error('NFT 转移模拟返回非标准结果', 'transfer_simulation_failed', 409)
        gas = hex_quantity(self.rpc(chain, 'eth_estimateGas', [transaction, 'latest']))
        gas_price = hex_quantity(self.rpc(chain, 'eth_gasPrice', []))
        if not 21000 <= gas <= 25_000_000 or not 0 < gas_price <= 10**16:
            error('节点返回不合理的 Gas 估计', 'invalid_rpc_response', 503)
        gas_limit = gas + max(5000, gas // 5)
        native_balance = hex_quantity(self.rpc(chain, 'eth_getBalance', [sender, 'latest']))
        if native_balance < gas_limit * gas_price:
            error('原生币不足以覆盖当前预估手续费', 'insufficient_gas', 409)
        self.finish(chain, snapshot)
        # Holdings/gates deliberately use confirmed state. A financial preview
        # must additionally check the current tip, since that confirmed block
        # can predate an ownership change. Future changes still require wallet
        # review and the actual transaction receipt; this is not a nonce lock.
        fresh = self.begin(chain, latest=True)
        if fresh['hash'].lower() != snapshot['hash'].lower() or fresh['number'] != snapshot['number']:
            if self.inspect(asset, fresh) != decimals:
                error('转移准备期间资产精度变化，请重新核对', 'asset_decimals_mismatch', 409)
            if self.balance(asset, sender, fresh, token_id) < amount:
                error('转移准备期间持仓已经变化，请刷新后重试', 'insufficient_onchain_balance', 409)
            repeated = self.rpc(chain, 'eth_call', [transaction, fresh['tag']])
            if (asset.standard == 'erc20' and abi_uint(repeated) != 1) or (asset.standard != 'erc20' and repeated != '0x'):
                error('最新区块转移模拟未通过，请重新准备', 'transfer_simulation_failed', 409)
            self.finish(chain, fresh)
            snapshot = fresh
        transaction.update({'chainId': hex(chain.chain_id), 'gas': hex(gas_limit), 'gasPrice': hex(gas_price)})
        fingerprint = hashlib.sha256(json.dumps(transaction, sort_keys=True, separators=(',', ':')).encode('ascii')).hexdigest()
        return {'status': 'awaiting_user', 'signed': False, 'broadcast': False, 'transaction': transaction,
            'asset': self.public_asset(asset), 'recipient': recipient, 'tokenId': token_id,
            'amount': display_units(amount, decimals), 'estimatedMaxFeeWei': str(gas_limit * gas_price),
            'simulation': {'passed': True, 'blockNumber': snapshot['number'], 'blockHash': snapshot['hash']},
            'preparedAt': self.timestamp(), 'expiresAt': self.timestamp(self.now() + 120),
            'fingerprint': fingerprint, 'requiresFreshPreparationBeforeSignature': True,
            'notice': '仅待签名交易草稿；未授权、签名或广播。Gas 为节点估算，签名前需重新准备并核对接收地址。'}

    @bounded_rpc_operation
    def receipt(self, wallets, body, *, login_nft_wallets=()):
        fields(body, {'chainId', 'transactionHash'})
        chain = self.chain(body.get('chainId'))
        tx_hash = body.get('transactionHash')
        if not isinstance(tx_hash, str) or not re.fullmatch(r'0x[0-9a-fA-F]{64}', tx_hash):
            error('交易哈希无效', 'invalid_transaction_hash')
        if hex_quantity(self.rpc(chain, 'eth_chainId', [])) != chain.chain_id:
            error('RPC 网络与配置不符', 'rpc_chain_mismatch', 503)
        tx = self.rpc(chain, 'eth_getTransactionByHash', [tx_hash])
        if tx is None:
            return {'status': 'not_found', 'confirmed': False, 'transactionHash': tx_hash, 'chainId': chain.chain_id}
        if not isinstance(tx, dict) or not isinstance(tx.get('hash'), str) or tx['hash'].lower() != tx_hash.lower():
            error('RPC 交易响应不符', 'invalid_rpc_response', 503)
        sender, target = address(tx.get('from')), address(tx.get('to'))
        if not any(w['address'].lower() == sender and w['chainId'] == chain.chain_id for w in wallets):
            if (not any(w['address'] == sender and w['chainId'] == chain.chain_id for w in login_nft_wallets)
                    or not self.is_login_nft_transfer(chain.chain_id, sender, target, tx)):
                error('此交易不属于当前账号已关联钱包', 'transaction_owner_required', 403)
        if not any(a.contract == target and a.chain_id == chain.chain_id for a in self.transfer_assets(dm=True).values()):
            error('交易目标未登记', 'asset_not_configured', 403)
        receipt = self.rpc(chain, 'eth_getTransactionReceipt', [tx_hash])
        result = {'transactionHash': tx_hash, 'chainId': chain.chain_id, 'confirmed': False, 'confirmations': 0}
        if receipt is None:
            return {**result, 'status': 'pending'}
        if not isinstance(receipt, dict) or not isinstance(receipt.get('transactionHash'), str) or receipt['transactionHash'].lower() != tx_hash.lower():
            error('RPC 回执响应不符', 'invalid_rpc_response', 503)
        height, status = hex_quantity(receipt.get('blockNumber')), hex_quantity(receipt.get('status'))
        if status not in {0, 1}:
            error('RPC 回执状态无效', 'invalid_rpc_response', 503)
        block = self.rpc(chain, 'eth_getBlockByNumber', [hex(height), False])
        self.validate_block(block, height)
        if block['hash'].lower() != str(receipt.get('blockHash', '')).lower():
            error('交易回执区块已被重组', 'chain_reorganized', 409)
        head = hex_quantity(self.rpc(chain, 'eth_blockNumber', []))
        confirmations = max(0, head - height + 1)
        return {**result, 'status': 'success' if status else 'reverted', 'blockNumber': height,
            'blockHash': block['hash'], 'confirmations': confirmations,
            'confirmed': confirmations >= chain.confirmations, 'localLedgerChanged': False}

    def is_login_nft_transfer(self, chain_id, sender, target, transaction):
        asset = next((a for a in self.transfer_assets().values()
                      if a.chain_id == chain_id and a.contract == target), None)
        if asset is None or not login_nft_asset(asset):
            return False
        calldata = str(transaction.get('input', '')).lower()
        # Check the exact native ABI forms generated by prepare_transfer.
        prefix = '0x' + SELECTORS['transfer721' if asset.standard == 'erc721' else 'transfer1155']
        prefix += address_word(sender)
        parameters = r'0{24}[0-9a-f]{40}[0-9a-f]{64}'
        if asset.standard == 'erc1155':
            parameters += r'[0-9a-f]{64}' + uint_word(160) + uint_word(0)
        return re.fullmatch(prefix + parameters, calldata) is not None

    def timestamp(self, value=None):
        return datetime.fromtimestamp(self.now() if value is None else value, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def login_nft_asset(asset):
    return asset.chain_id == LOGIN_NFT_CHAIN_ID and asset.standard in ('erc721', 'erc1155')


class ChainService:
    """Router bridge. Existing HTTP layer owns auth/session/CSRF/Origin/rate limits."""
    def __init__(self, store, *, fail, config_path=None, config=None, transport=None, now=time.time):
        self.store, self.fail = store, fail
        self.runtime = ChainRuntime(config, config_path=config_path, transport=transport, now=now)
        from portfolio import Portfolio
        self.portfolio = Portfolio(self)

    def wallets(self, uid, db=None, *, for_gate=False):
        if db is None:
            with self.store.connect() as connection:
                return self.wallets(uid, connection,for_gate=for_gate)
        if not db.execute('SELECT 1 FROM users WHERE id=?', (uid,)).fetchone():
            self.fail('请先登录', 'unauthorized', 401)
        rows=list(db.execute('''SELECT w.address,n.chain_id,n.gate_enabled FROM identity_wallets w
            JOIN identity_wallet_networks n ON n.address=w.address WHERE w.user_id=?
            UNION ALL SELECT w.address,w.chain_id,1 FROM identity_wallets w WHERE w.user_id=?
            AND NOT EXISTS(SELECT 1 FROM identity_wallet_networks n WHERE n.address=w.address) ORDER BY address,chain_id''',(uid,uid)))
        if len({r['address'] for r in rows}) > 16:
            self.fail('最多同时读取 16 个已关联钱包，请先减少关联', 'too_many_linked_wallets', 409)
        linked = [{'address': row['address'], 'chainId': row['chain_id']} for row in rows if not for_gate or row['gate_enabled']]
        if for_gate and getattr(self.store, 'identity', None):
            linked.extend(self.store.identity.transfer.gate_wallets(db, uid))
        return linked

    def verified_login_addresses(self, uid, db):
        return [row[0] for row in db.execute("""SELECT s.subject FROM auth_subjects s
            WHERE s.user_id=? AND s.provider='wallet'
            AND NOT EXISTS (SELECT 1 FROM identity_wallets w WHERE w.address=s.subject AND w.user_id<>s.user_id)
            ORDER BY s.created,s.subject""", (uid,))]

    def login_nft_wallets(self, uid, db=None, *, linked=None):
        """Use verified sign-in identities only in the X Layer NFT flow."""
        if not any(login_nft_asset(asset) for asset in self.runtime.transfer_assets().values()):
            return []
        if db is None:
            with self.store.connect() as connection:
                return self.login_nft_wallets(uid, connection, linked=linked)
        if linked is None:
            linked = self.wallets(uid, db)
        linked_here = {wallet['address'].lower() for wallet in linked if wallet['chainId'] == LOGIN_NFT_CHAIN_ID}
        return [{'address': address, 'chainId': LOGIN_NFT_CHAIN_ID}
                for address in self.verified_login_addresses(uid, db) if address not in linked_here]

    def eligibility_for_rule(self, uid, rule, db=None, *, validate_assets=False):
        """Production gate hook, checking RPC anew; never reads the demo ledger.

        The original rule stores human tokenMin values (at most eight decimals).
        Those remain human amounts and are compared at the token's real precision;
        multiplying a local 1e8 integer by an assumed chain precision is forbidden.
        ERC1155 collection counts are undefined, so the original nftMin field maps
        only to a registered ERC721 collection. Explicit ERC1155 IDs use the newer
        criteria endpoint instead. Level classification reuses the same snapshot.
        """
        from admission_groups import GROUPED, grouped_eligibility
        if isinstance(rule, dict) and rule.get('operator') == GROUPED:
            return self.execute(lambda: grouped_eligibility(self, uid, rule, db, validate_assets))
        if isinstance(rule, dict) and rule.get('operator') == ANY_CHAIN_OPERATOR:
            return self.execute(lambda: self._any_chain_eligibility(uid, rule, db, validate_assets))
        return self.execute(lambda: self._eligibility_for_rule(uid, rule, db, validate_assets))

    def _any_chain_eligibility(self, uid, rule, db, validate_assets):
        branches = rule.get('chainRules')
        if (not isinstance(branches, list) or len(branches) != len(ADMISSION_CHAIN_IDS) or
                any(not isinstance(item, dict) or item.get('operator') not in tuple(ASSET_OPERATORS)
                    or type(item.get('chainId')) is not int for item in branches) or
                {item['chainId'] for item in branches} != set(ADMISSION_CHAIN_IDS)):
            error('双链持仓规则无效', 'invalid_gate_rule', 503)

        failures, results = [], []
        for branch in branches:
            try:
                result = self._eligibility_for_rule(uid, branch, db, validate_assets)
            except ChainError as exc:
                if validate_assets:
                    raise
                failures.append(exc)
                continue
            if result['eligible'] and not validate_assets:
                return {**result, 'matchedChainId': branch['chainId']}
            results.append(result)

        if failures:
            raise failures[0]
        return {**results[0], 'blocks': [block for result in results for block in result['blocks']]}

    @bounded_rpc_operation
    def _eligibility_for_rule(self, uid, rule, db, validate_assets):
        if not isinstance(rule, dict):
            error('社区持仓规则无效', 'invalid_gate_rule', 503)
        stored_operator = rule.get('operator', 'AND')
        extended = isinstance(stored_operator, str) and stored_operator in ASSET_OPERATORS
        operator = ASSET_OPERATORS[stored_operator] if extended else stored_operator
        levels = rule.get('levels', [])
        extras = rule.get('extraAssets', [])
        if (operator not in ('AND', 'OR') or not isinstance(levels, list) or len(levels) > 8 or
                ('extraAssets' in rule) != extended or not isinstance(extras, list) or len(extras) > 4):
            error('社区持仓规则无效', 'invalid_gate_rule', 503)

        def threshold(value):
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                error('社区代币门槛无效', 'invalid_gate_rule', 503)
            try:
                numeric = Decimal(str(value))
                if not numeric.is_finite() or numeric < 0 or numeric > Decimal('184467440737.09551615'):
                    raise ValueError()
                normalized = format(numeric, 'f')
                exact_units(normalized, 8)
                return normalized
            except (InvalidOperation, ValueError, ChainError):
                error('社区代币门槛必须为最多八位小数的非负值', 'invalid_gate_rule', 503)

        def normalize(item):
            if not isinstance(item, dict) or item.get('operator', 'AND') not in {'AND', 'OR'}:
                error('社区等级规则无效', 'invalid_gate_rule', 503)
            nft = item.get('nftMin', 0)
            if type(nft) is not int or not 0 <= nft <= 2**32 - 1:
                error('社区 NFT 门槛无效', 'invalid_gate_rule', 503)
            return {'tokenMin': threshold(item.get('tokenMin', 0)), 'nftMin': nft, 'operator': item.get('operator', 'AND')}

        base = normalize({**rule, 'operator': operator})
        base_count = int(Decimal(base['tokenMin']) > 0) + int(base['nftMin'] > 0)
        if base_count+len(extras)>4:
            error('最多可设置四项持仓条件', 'invalid_gate_rule', 503)
        extra_thresholds = {}
        for index, item in enumerate(extras):
            if not isinstance(item, dict) or item.get('standard') not in ('erc20', 'erc721'):
                error('额外持仓条件无效', 'invalid_gate_rule', 503)
            value = item.get('minimum')
            extra = normalize({'tokenMin': value} if item['standard'] == 'erc20' else {'nftMin': value})
            if Decimal(extra['tokenMin']) == 0 and extra['nftMin'] == 0:
                error('额外持仓门槛须大于零', 'invalid_gate_rule', 503)
            extra_thresholds[index] = extra
        normalized_levels = [normalize(item) for item in levels]
        needed = [base] + normalized_levels
        need_token = any(Decimal(item['tokenMin']) > 0 for item in needed)
        need_nft = any(item['nftMin'] > 0 for item in needed)
        base_has_conditions = base_count > 0
        if extended and not base_has_conditions and not extras:
            error('至少设置一项持仓门槛', 'invalid_gate_rule', 503)
        if not need_token and not need_nft and not extras:
            label = levels[-1].get('name', '普通成员') if levels else '普通成员'
            return {'eligible': True, 'level': label, 'source': 'unrestricted-rule', 'blocks': [], 'localLedgerUsed': False}
        chain = self.runtime.chain(rule.get('chainId'))
        mapped = {}
        specs = [(key, standard, rule.get(key)) for key, standard, required in
                 [('contract', 'erc20', need_token), ('nftContract', 'erc721', need_nft)] if required]
        specs.extend((index, item['standard'], item.get('contract')) for index, item in enumerate(extras))
        for key, standard, configured_address in specs:
            try:
                contract = address(configured_address)
            except ChainError:
                error('受限社区必须配置真实门槛合约', 'gate_contract_required', 503)
            candidates = [a for a in self.runtime.assets.values() if a.chain_id == chain.chain_id and a.contract == contract]
            if len(candidates) == 1 and candidates[0].standard == standard:
                mapped[key] = candidates[0]
            elif extended and not candidates:
                mapped[key] = Asset('', chain.chain_id, contract, standard, '', '', custom_gate=True)
            else:
                error('门槛合约须唯一登记为正确的资产标准', 'gate_asset_not_configured', 503)
        wallets = [] if validate_assets else self.wallets(uid, db,for_gate=True)
        owners = sorted(set(address(w['address']) for w in wallets if w['chainId'] == chain.chain_id))
        if not owners and not validate_assets:
            base_unrestricted = not base_has_conditions and not extras
            return {'eligible': base_unrestricted, 'level': '普通成员' if base_unrestricted else '访客',
                'source': 'unlinked-wallet', 'blocks': [], 'localLedgerUsed': False}
        snapshot = self.runtime.begin(chain)
        values, decimals,contributions = {}, {},{owner:{'address':owner,'chainId':chain.chain_id} for owner in owners}
        for key, asset in mapped.items():
            decimals[key] = self.runtime.inspect(asset, snapshot)
            if validate_assets:
                # Saving a rule does not require the operator to hold the asset.
                self.runtime.balance(asset, asset.contract, snapshot)
            values[key]=0
            for owner in owners:
                raw=self.runtime.balance(asset,owner,snapshot)
                values[key]+=raw
                if key in ('contract', 'nftContract'):
                    contributions[owner]['tokenBalance' if key=='contract' else 'nftCount']=display_units(raw,decimals[key])
        self.runtime.finish(chain, snapshot)

        token_raw, token_decimals = values.get('contract', 0), decimals.get('contract', 8)
        circuit_hashes = []

        def matches(item, token_key='contract', nft_key='nftContract'):
            token = values.get(token_key, 0)
            precision = decimals.get(token_key, 8)
            nft = values.get(nft_key, 0)
            policy_units = min(token * 10**8 // 10**precision, 2**64 - 1)
            checks = []
            if Decimal(item['tokenMin']) > 0:
                checks.append(token >= exact_units(item['tokenMin'], precision))
            if item['nftMin'] > 0:
                checks.append(nft >= item['nftMin'])
            direct = (all(checks) if item['operator'] == 'AND' else any(checks)) if checks else True
            try:
                import tapeout
                result = tapeout.evaluate_rule({**item, 'chainId': chain.chain_id}, display_units(policy_units, 8), min(nft, 2**32 - 1))
                if result['eligible'] != direct:
                    raise ValueError('comparison disagreement')
                circuit_hashes.append(result['sha256'])
            except Exception:
                error('资格电路执行或精确持仓比较不一致，已拒绝访问', 'gate_circuit_failed', 503)
            return direct

        checks = [matches(base)] if base_has_conditions or not extras else []
        for index, item in extra_thresholds.items():
            checks.append(matches(item, index, index))
        eligible = all(checks) if operator == 'AND' else any(checks)
        label = '普通成员' if eligible else '访客'
        if eligible or validate_assets:
            for item, normalized in zip(levels, normalized_levels):
                if matches(normalized) and eligible:
                    label = item.get('name', '普通成员')
        return {'eligible': eligible, 'level': label, 'source': 'configured-rpc',
            'walletContributions':list(contributions.values()),'linkedWalletCount':len(owners),
            'totals':{'tokenBalance':display_units(token_raw,token_decimals),'nftCount':str(values.get('nftContract',0))},
            'blocks': [{'chainId': chain.chain_id, 'number': snapshot['number'], 'hash': snapshot['hash']}],
            'checkedAt': self.runtime.timestamp(), 'localLedgerUsed': False,
            'circuit': {'format': 'TAP-02/NAND', 'execution': 'server-local', 'onChainExecution': False,
                'netlistHashes': circuit_hashes, 'policyUnits': str(min(token_raw * 10**8 // 10**token_decimals, 2**64 - 1)),
                'nftCount': min(values.get('nftContract', 0), 2**32 - 1)}}

    def qualified(self, db, uid, conv):
        if conv['kind'] in {'normal', 'dm'}:
            return True
        try:
            rule = json.loads(conv['rule'])
        except (TypeError, ValueError):
            self.fail('社区持仓规则无效', 'invalid_gate_rule', 503)
        return self.eligibility_for_rule(uid, rule, db)['eligible']

    def level(self, db, uid, conv, member):
        if not member:
            return '访客'
        if conv['kind'] != 'dm' and conv['owner_id'] == uid:
            return '创建者'
        if conv['kind'] in {'normal', 'dm'}:
            return '社区成员'
        try:
            rule = json.loads(conv['rule'])
        except (TypeError, ValueError):
            self.fail('社区持仓规则无效', 'invalid_gate_rule', 503)
        return self.eligibility_for_rule(uid, rule, db)['level']

    def execute(self, action):
        try:
            return action()
        except ChainError as exc:
            self.fail(exc.message, exc.code, exc.status)

    def get(self, uid, path, query):
        if path == '/api/chain/portfolio':
            if query:
                self.fail('资产估值范围无效', 'invalid_chain_request')
            if not self.runtime.networks:
                self.fail('链上资产暂未配置', 'chain_not_configured', 503)
            return self.execute(lambda: self.portfolio.get(uid))
        if path == '/api/chain/owned-nfts':
            return self.execute(lambda: self.owned_nfts(uid,query))
        if path == '/api/chain/admission-owned-nfts':
            return self.execute(lambda: self.owned_nfts(uid, query, for_admission=True))
        if path == '/api/chain/admission-nfts':
            if query not in ({'chainId': ['196']}, {'chainId': ['56']}):
                self.fail('链资产查询字段无效', 'invalid_chain_request')
            chain_id = int(query['chainId'][0])
            with self.store.connect() as db:
                wallets = [w for w in self.store.identity.transfer.gate_wallets(db, uid) if w['chainId'] == chain_id]
            return self.execute(lambda: self.runtime.holdings(wallets, admission_nft_chain=chain_id))
        if path == '/api/chain/dm-recipient':
            if set(query)!={'conversationId'} or len(query['conversationId'])!=1:
                self.fail('私聊会话无效','invalid_chain_request')
            with self.store.connect() as db:
                return self.dm_recipient(db,uid,query['conversationId'][0])
        if path == '/api/chain/dm-nfts':
            return self.execute(lambda: self.dm_nfts(uid,query))
        wallets = self.wallets(uid)
        if path == '/api/chain/status':
            assets=[self.runtime.public_asset(asset) for asset in self.runtime.transfer_assets().values()]
            dm_assets=[{**self.runtime.public_asset(asset),'name':DM_MINER_NAMES.get(asset.asset_id,asset.name)}
                       for asset in self.runtime.transfer_assets(dm=True).values()]
            return {**self.runtime.status(), 'transferAssets': assets, 'dmTransferAssets': dm_assets,
                    'userId': uid, 'linkedWalletCount': len(wallets),
                    'nftLoginWallets': self.login_nft_wallets(uid, linked=wallets)}
        if path == '/api/chain/holdings':
            if set(query) in ({'chainId'}, {'chainId', 'scope'}):
                chains = query['chainId']
                if (len(chains)!=1 or not re.fullmatch(r'[1-9][0-9]{0,9}',chains[0])
                        or ('scope' in query and query['scope'] != ['nft'])):
                    self.fail('请选择有效网络','invalid_chain_request')
                cid = int(chains[0])
                nft_only = 'scope' in query
                if nft_only and cid == LOGIN_NFT_CHAIN_ID:
                    wallets += self.login_nft_wallets(uid, linked=wallets)
                from asset_reads import display_holdings
                return self.execute(lambda: display_holdings(self.runtime, wallets, cid, nft_only=nft_only))
            if set(query) - {'assetId'} or len(query.get('assetId', [])) > 1:
                self.fail('链资产查询字段无效', 'invalid_chain_request')
            asset_id = query.get('assetId', [None])[0]
            return self.execute(lambda: self.runtime.holdings(wallets, asset_id))
        self.fail('链接口不存在', 'not_found', 404)

    def nft_wallet(self, db, uid, asset_id, wallet_address, *, for_admission=False, for_nft_operation=False):
        asset=self.runtime.transfer_asset(asset_id,dm=True)
        if asset.standard not in ('erc721','erc1155'):
            error('仅支持 NFT 资产')
        wallet=address(wallet_address)
        if for_admission:
            if asset.standard != 'erc721':
                error('此入口只显示 ERC721 NFT')
            wallets = self.store.identity.transfer.gate_wallets(db, uid)
        else:
            wallets = self.wallets(uid,db)
            if for_nft_operation and login_nft_asset(asset):
                registered = self.runtime.transfer_assets().get(asset_id)
                if registered == asset:
                    wallets += self.login_nft_wallets(uid, db, linked=wallets)
        if not any(w['address'].lower()==wallet and w['chainId']==asset.chain_id for w in wallets):
            error('请选择本账号已关联的对应网络钱包','linked_wallet_required',403)
        return asset,wallet

    def owned_nfts(self,uid,query,*,for_admission=False):
        from nft_transfer import NFTTransferView
        required={'assetId','from'}
        if (not required <= set(query) or set(query)-required-{'tokenId','offset'} or
                any(len(values)!=1 for values in query.values()) or {'tokenId','offset'}<=set(query)):
            error('NFT 查询参数不正确')
        args={key:value[0] for key,value in query.items()}
        with self.store.connect() as db:
            asset,wallet=self.nft_wallet(db,uid,args['assetId'],args['from'],
                                         for_admission=for_admission,for_nft_operation=True)
        return NFTTransferView(self.runtime,self.store.mining).read(asset,wallet,args.get('tokenId'),args.get('offset','0'))

    def dm_nfts(self,uid,query):
        from nft_transfer import NFTTransferView
        required={'conversationId','assetId','from'}
        if (not required <= set(query) or set(query)-required-{'tokenId','offset'} or
                any(len(value)!=1 for value in query.values()) or {'tokenId','offset'}<=set(query)):
            error('NFT 查询参数不正确')
        args={key:value[0] for key,value in query.items()}
        asset=self.runtime.transfer_asset(args['assetId'],dm=True)
        if asset.standard!='erc721': error('此入口只显示 ERC721 NFT')
        sender=address(args['from'])
        with self.store.connect() as db:
            recipient=self.dm_recipient(db,uid,args['conversationId'])
            if not any(wallet['chainId']==asset.chain_id for wallet in recipient['wallets']):
                error('对方尚未设置此网络的可用收款钱包','dm_recipient_wallet_required',409)
            if not any(wallet['address'].lower()==sender and wallet['chainId']==asset.chain_id for wallet in self.wallets(uid,db)):
                error('发送钱包未关联当前账号及所选链','linked_wallet_required',403)
        return NFTTransferView(self.runtime,self.store.mining).read(asset,sender,args.get('tokenId'),args.get('offset','0'))

    def dm_recipient(self, db, uid, conversation_id):
        if not isinstance(conversation_id,str) or not 1<=len(conversation_id)<=80:
            self.fail('私聊会话无效','invalid_chain_request')
        conversation,_=self.store.member(db,uid,conversation_id)
        peers=[row[0] for row in db.execute('SELECT user_id FROM members WHERE conversation_id=? AND user_id<>?',(conversation_id,uid))]
        if conversation['kind']!='dm' or len(peers)!=1:
            self.fail('此功能仅限两人的私聊','transfer_requires_dm',403)
        peer=peers[0]
        self.store.community.assert_send(db,uid,conversation_id)
        linked=self.wallets(peer,db)
        identity=self.store.identity
        primary=identity.primary_wallet(db,peer) if identity else None
        targets=[]
        for chain_id in self.runtime.networks:
            addresses=[w['address'] for w in linked if w['chainId']==chain_id]
            chosen=identity.preferred_address(primary,addresses) if primary else None
            if not chosen and len(addresses)==1:chosen=addresses[0]
            if chosen:targets.append({'chainId':chain_id,'address':chosen})
        return {'name':self.store.user(db,peer)['name'],'wallets':targets}

    def prepare_dm_transfer(self,uid,wallets,body):
        fields(body,{'assetId','from','to','tokenId','amount','conversationId'})
        asset=self.runtime.transfer_asset(body.get('assetId'),dm=True)
        with self.store.connect() as db:
            recipient=self.dm_recipient(db,uid,body['conversationId'])
        chosen=next((row['address'] for row in recipient['wallets'] if row['chainId']==asset.chain_id),None)
        if not chosen:
            error('对方尚未设置此网络的可用收款钱包','dm_recipient_wallet_required',409)
        if chosen!=address(body.get('to')):
            error('对方的收款钱包已变化，请重新打开转账核对','dm_recipient_changed',409)
        prepared=self.runtime.prepare_transfer(wallets,{key:value for key,value in body.items() if key!='conversationId'},dm=True)
        with self.store.connect() as db:
            fresh=self.dm_recipient(db,uid,body['conversationId'])
        if {'chainId':asset.chain_id,'address':chosen} not in fresh['wallets']:
            error('对方的收款钱包已变化，请重新打开转账核对','dm_recipient_changed',409)
        return prepared

    def post(self, uid, path, body):
        wallets = self.wallets(uid)
        if path == '/api/chain/eligibility':
            return self.execute(lambda: self.runtime.eligibility(self.wallets(uid,for_gate=True), body))
        if path == '/api/chain/prepare-transfer':
            if isinstance(body,dict) and 'conversationId' in body:
                return self.execute(lambda: self.prepare_dm_transfer(uid,wallets,body))
            asset_id = body.get('assetId') if isinstance(body, dict) else None
            selected = self.runtime.transfer_assets().get(asset_id) if isinstance(asset_id, str) else None
            if selected is not None and login_nft_asset(selected):
                wallets += self.login_nft_wallets(uid, linked=wallets)
            return self.execute(lambda: self.runtime.prepare_transfer(wallets, body))
        if path == '/api/chain/receipt':
            login = self.login_nft_wallets(uid, linked=wallets) if isinstance(body, dict) and body.get('chainId') == LOGIN_NFT_CHAIN_ID else ()
            return self.execute(lambda: self.runtime.receipt(wallets, body, login_nft_wallets=login))
        self.fail('链接口不存在', 'not_found', 404)
