"""Public TapeCode-Test1 reveal traits and verified X Layer holdings."""

from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from threading import BoundedSemaphore, Lock
import time

from chain_runtime import abi_address, address, bounded_rpc_operation, error, number
from nft_transfer import NFTTransferView, TEST1_CONTRACT, TEST1_MAX_ID, test1_art
from test1_traits import load_test1_traits


PAGE_SIZE = 12
PAGE_TTL = 120
PAGE_CACHE_SIZE = 128
INDEX_REFRESH_INTERVAL = 8
NETLIST_TIERS = (('A', 100, 100), ('B', 120, 176), ('C', 181, 258),
                 ('D', 262, 353), ('E', 356, 938))


@dataclass(frozen=True)
class OwnershipIndex:
    block_number: int
    block_hash: str
    created: float
    wallets: dict


class Test1Lookup:
    def __init__(self, runtime, *, clock=time.monotonic):
        self.runtime = runtime
        self.clock = clock
        self.index = None
        self.index_lock = Lock()
        self.pages = OrderedDict()
        self.page_lock = Lock()
        self.wallet_slots = BoundedSemaphore(2)

    def lookup(self, body):
        if not isinstance(body, dict):
            error('请输入藏品编号或 X Layer 钱包地址', 'invalid_test1_lookup')
        if set(body) == {'tokenId'}:
            token = number(body['tokenId'], positive=True)
            if token > TEST1_MAX_ID:
                error('Test1 编号必须在 1 到 10000 之间', 'invalid_test1_lookup')
            return self.result((token,), 0, None)
        if 'address' not in body or set(body) - {'address', 'offset', 'blockNumber'}:
            error('请输入藏品编号或 X Layer 钱包地址', 'invalid_test1_lookup')

        wallet = address(body['address'])
        offset = body.get('offset', 0)
        block = body.get('blockNumber')
        if (type(offset) is not int or not 0 <= offset < TEST1_MAX_ID
                or offset % PAGE_SIZE != 0 or (offset == 0 and 'blockNumber' in body)
                or (offset and (type(block) is not int or not 0 <= block < 2**53))):
            error('Test1 持仓分页参数不正确', 'invalid_test1_lookup')
        if offset:
            ids = self.cached_ids(wallet, block)
            if offset >= len(ids):
                error('Test1 持仓分页参数不正确', 'invalid_test1_lookup')
        else:
            if not self.wallet_slots.acquire(blocking=False):
                error('Test1 持仓查询繁忙，请稍后重试', 'test1_lookup_busy', 503)
            try:
                ids, block = self.read_wallet(wallet)
            finally:
                self.wallet_slots.release()
            if len(ids) > PAGE_SIZE:
                self.cache_ids(wallet, block, ids)
        return self.result(ids, offset, block)

    @staticmethod
    def result(ids, offset, block):
        traits = load_test1_traits()
        items = []
        for token in ids[offset:offset + PAGE_SIZE]:
            token_id = str(token)
            ranking = traits.get(token_id)
            rarity, nand, size = ranking or (None, None, None)
            tier = next((name for name, low, high in NETLIST_TIERS if low <= size <= high), None) if ranking else None
            items.append({'tokenId': token_id, 'imageUrl': test1_art(token) if ranking else '/brand/tapecode-test1-cover.webp',
                          'rarity': rarity, 'nand': nand, 'netlistSize': size, 'netlistTier': tier,
                          'revealed': ranking is not None})
        next_offset = offset + PAGE_SIZE
        return {'items': items, 'count': len(ids), 'nextOffset': next_offset if next_offset < len(ids) else None,
                'blockNumber': block}

    def cached_ids(self, wallet, block):
        key = (wallet, block)
        with self.page_lock:
            saved = self.pages.get(key)
            if saved and saved[0] > self.clock():
                self.pages.move_to_end(key)
                return saved[1]
            self.pages.pop(key, None)
        error('持仓快照已过期，请重新查询钱包', 'test1_snapshot_expired', 409)

    def cache_ids(self, wallet, block, ids):
        key = (wallet, block)
        with self.page_lock:
            self.pages[key] = (self.clock() + PAGE_TTL, ids)
            self.pages.move_to_end(key)
            if len(self.pages) > PAGE_CACHE_SIZE:
                self.pages.popitem(last=False)

    @bounded_rpc_operation
    def read_wallet(self, wallet):
        runtime = self.runtime
        asset = runtime.asset('tapecode-test1-xlayer')
        if (asset.chain_id, asset.contract, asset.standard) != (196, TEST1_CONTRACT, 'erc721'):
            error('Test1 合约配置不可用', 'test1_lookup_unavailable', 503)
        chain = runtime.chain(asset.chain_id)
        snapshot = runtime.begin(chain)
        count = runtime.balance(asset, wallet, snapshot)
        if not 0 <= count <= TEST1_MAX_ID:
            error('Test1 链上持仓数量异常', 'invalid_rpc_response', 503)
        ids = ()
        if count:
            index = self.index
            ids = self.verified_candidates(index, asset, chain, snapshot, wallet, count)
            if ids is None:
                index = self.refresh_index(index, asset, chain, snapshot)
                ids = self.verified_candidates(index, asset, chain, snapshot, wallet, count)
                if ids is None:
                    error('暂时无法核对完整的 Test1 持仓，请稍后重试', 'test1_lookup_incomplete', 503)
        runtime.finish(chain, snapshot)
        return ids, snapshot['number']

    def verified_candidates(self, index, asset, chain, snapshot, wallet, count):
        ids = index.wallets.get(wallet, ()) if index else ()
        if len(ids) != count:
            return None
        if index.block_hash.lower() == snapshot['hash'].lower():
            return ids
        # Equal balance alone misses a transfer out paired with a transfer in.
        matches = self.owner_view().scan_owners(asset, chain, snapshot, wallet, ids, count)
        return ids if len(matches) == count else None

    def refresh_index(self, previous, asset, chain, snapshot):
        if not self.index_lock.acquire(blocking=False):
            error('Test1 持仓正在更新，请稍后重试', 'test1_lookup_busy', 503)
        try:
            if self.index is not previous:
                return self.index
            if previous and (previous.block_number >= snapshot['number']
                             or self.clock() - previous.created < INDEX_REFRESH_INTERVAL):
                error('Test1 持仓正在更新，请稍后重试', 'test1_lookup_busy', 503)

            wallets = defaultdict(list)
            view = self.owner_view()
            # Test1 does not implement ERC721Enumerable. Reuse the same bounded
            # Multicall reads for one shared index, then verify wallet candidates
            # individually on each later snapshot.
            for batch in view.owner_batches(asset, chain, snapshot, range(TEST1_MAX_ID, 0, -1)):
                for token_id, raw in batch:
                    owner = abi_address('0x' + raw.hex())
                    wallets[owner].append(token_id)
            self.runtime.finish(chain, snapshot)
            self.index = OwnershipIndex(snapshot['number'], snapshot['hash'], self.clock(),
                                        {owner: tuple(ids) for owner, ids in wallets.items()})
            return self.index
        finally:
            self.index_lock.release()

    def owner_view(self):
        return NFTTransferView(self.runtime, None)
