"""Local account wallet links, with optional official EIP-191 verification.

No RPC, private keys, login impersonation, transactions or asset authorization.
The existing server owns authentication, CSRF and loopback Origin enforcement.
"""
from __future__ import annotations

import re
import secrets
from urllib.parse import urlsplit
import networks
from identity_transfer import TransferProof

try:
    from eth_account import Account
    from eth_account.messages import encode_defunct
except Exception:  # An unavailable/broken optional dependency must fail closed.
    Account = None
    encode_defunct = None

DOMAIN = "127.0.0.1"
URI = "http://127.0.0.1/tapecircle/local-account-link"
CHALLENGE_SECONDS = 300
CHAINS = networks.WALLET_LINK_CHAINS
DUAL_LINK_SCOPE = "xlayer-bnb"
DUAL_LINK_CHAINS = (196, 56)
DUAL_LINK_CONTEXT = 0  # No active chain is asserted by this fixed-scope message.
SCOPES = {"community-identity", "community-content"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS identity_challenges (
 id TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id),address TEXT NOT NULL,
 chain_id INTEGER NOT NULL,nonce TEXT UNIQUE NOT NULL,message TEXT NOT NULL,
 created REAL NOT NULL,expires REAL NOT NULL,consumed REAL);
CREATE INDEX IF NOT EXISTS identity_challenges_user ON identity_challenges(user_id,expires);
CREATE TABLE IF NOT EXISTS identity_wallets (
 address TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id),chain_id INTEGER NOT NULL,
 linked REAL NOT NULL,proof_kind TEXT NOT NULL DEFAULT 'eip191-personal-sign');
CREATE INDEX IF NOT EXISTS identity_wallets_user ON identity_wallets(user_id);
CREATE TABLE IF NOT EXISTS identity_primary_wallets (
 user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
 address TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS identity_wallet_networks (
 address TEXT NOT NULL REFERENCES identity_wallets(address) ON DELETE CASCADE,
 chain_id INTEGER NOT NULL,linked REAL NOT NULL,gate_enabled INTEGER NOT NULL DEFAULT 1 CHECK(gate_enabled IN (0,1)),
 PRIMARY KEY(address,chain_id));
CREATE TABLE IF NOT EXISTS identity_communities (
 id TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id),
 conversation_id TEXT NOT NULL REFERENCES conversations(id),container TEXT NOT NULL,
 chain_id INTEGER NOT NULL,scope TEXT NOT NULL,created REAL NOT NULL,archived INTEGER NOT NULL DEFAULT 0,
 UNIQUE(conversation_id,container,chain_id,scope));
"""


class IdentityService:
    def __init__(self, store, *, fail, text_field, integer, now, iso, ident):
        self.store, self.fail, self.text, self.integer = store, fail, text_field, integer
        self.now, self.iso, self.ident = now, iso, ident
        with store.connect() as db:
            db.executescript(SCHEMA)
            db.execute('INSERT OR IGNORE INTO identity_wallet_networks(address,chain_id,linked) SELECT address,chain_id,linked FROM identity_wallets')
        self.transfer = TransferProof(self)

    def context(self):
        runtime=getattr(self.store,'runtime',None)
        if runtime and runtime.mode=='production':
            return urlsplit(runtime.origin).netloc,runtime.origin+'/account-wallet-link'
        return DOMAIN,URI

    def fields(self, body, allowed):
        if not isinstance(body, dict) or set(body) - set(allowed):
            self.fail("身份请求含不支持的字段", "invalid_request")

    def address(self, value):
        value = self.text(value, "钱包地址", 42, True)
        if not re.fullmatch(r"0x[0-9a-fA-F]{40}", value) or int(value[2:], 16) == 0:
            self.fail("钱包地址格式不正确", "invalid_address")
        return value.lower()

    def chain(self, value):
        value = self.integer(value, "链 ID", 1, 2_147_483_647)
        if value not in CHAINS:
            self.fail("仅支持 BNB(56)、X Layer(196)、Base(8453)", "unsupported_chain")
        return value

    def crypto(self):
        if Account is None or encode_defunct is None:
            self.fail("钱包签名校验未启用：请按 IDENTITY.md 安装可选钱包依赖后重新启动", "wallet_verification_disabled", 503)

    def user(self, db, uid):
        if not db.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
            self.fail("请先登录本地账户", "unauthorized", 401)

    def owner(self, db, uid, cid):
        # Apply the same current membership/asset policy as other community APIs.
        self.store.member(db, uid, cid)
        return self.store.owner(db, uid, cid)

    def wallet_json(self, row):
        return {"address": row["address"], "chainId": row["chain_id"],
                "chainName": CHAINS.get(row["chain_id"], ""), "linkedAt": self.iso(row["linked"]),
                "proof": row["proof_kind"], "scope": "local-account-link",
                "assetEligibilityVerified": False, "communityAuthorityGranted": False,
                "participatesInGates": bool(row['gate_enabled']) if 'gate_enabled' in row.keys() else True}

    def record_json(self, row):
        return {"id": row["id"], "conversationId": row["conversation_id"], "container": row["container"],
                "chainId": row["chain_id"], "scope": row["scope"], "createdAt": self.iso(row["created"]),
                "status": "prepared", "verified": False, "holderControlVerified": False,
                "published": False, "communityAuthorityGranted": False}

    def wallet_choices(self, db, uid):
        login_addresses = [row[0] for row in db.execute(
            "SELECT subject FROM auth_subjects WHERE user_id=? AND provider='wallet' ORDER BY created,subject", (uid,))]
        return login_addresses

    def primary_wallet(self, db, uid, *, choices=None):
        login_addresses = self.wallet_choices(db, uid) if choices is None else choices
        saved = db.execute('SELECT address FROM identity_primary_wallets WHERE user_id=?', (uid,)).fetchone()
        external = saved[0] if saved else None
        if external and external not in login_addresses and not db.execute('''SELECT 1 FROM identity_wallets
            WHERE user_id=? AND address=? AND proof_kind='eip191-personal-sign' ''', (uid, external)).fetchone():
            external = None
        if external is None:
            linked = db.execute("""SELECT address FROM identity_wallets
                WHERE user_id=? AND proof_kind='eip191-personal-sign' ORDER BY linked,address LIMIT 1""", (uid,)).fetchone()
            external = login_addresses[0] if login_addresses else linked[0] if linked else None
        return {'kind': 'external', 'address': external}

    @staticmethod
    def preferred_address(primary, addresses):
        return primary['address'] if primary['address'] in addresses else None

    def set_primary_wallet(self, uid, body):
        self.fields(body, {'address','syncPacketReceivers'})
        sync_packets = body.get('syncPacketReceivers', False)
        if 'address' not in body or type(sync_packets) is not bool:
            self.fail('请选择一个已验证的钱包', 'invalid_request')
        address = self.address(body['address']) if body['address'] is not None else None
        with self.store.transaction() as db:
            self.user(db, uid)
            self.store.moderation.assert_active(db, uid)
            choices = self.wallet_choices(db, uid)
            if address:
                linked = db.execute('''SELECT 1 FROM identity_wallets WHERE user_id=? AND address=?
                    AND proof_kind='eip191-personal-sign' ''', (uid, address)).fetchone()
                if not linked and address not in choices:
                    self.fail('只能选择本人已验证的钱包', 'linked_wallet_required', 403)
                db.execute('''INSERT INTO identity_primary_wallets(user_id,address) VALUES(?,?)
                    ON CONFLICT(user_id) DO UPDATE SET address=excluded.address''', (uid, address))
            else:
                db.execute('DELETE FROM identity_primary_wallets WHERE user_id=?', (uid,))
            primary = self.primary_wallet(db, uid, choices=choices)
            packets = getattr(self.store,'public_packets',None)
            if sync_packets and packets:
                packets.follow_primary_wallet(db,uid,primary['address'])
            receivers = packets.wallet_preferences(db,uid) if packets else []
        return {'primaryWallet': primary, 'packetReceivers': receivers}

    def status(self, uid):
        with self.store.connect() as db:
            self.user(db, uid)
            wallets = [self.wallet_json(r) for r in db.execute('''SELECT w.address,w.user_id,n.chain_id,n.linked,w.proof_kind,n.gate_enabled
                FROM identity_wallets w JOIN identity_wallet_networks n ON n.address=w.address WHERE w.user_id=?
                UNION ALL SELECT w.*,1 FROM identity_wallets w WHERE w.user_id=? AND NOT EXISTS
                (SELECT 1 FROM identity_wallet_networks n WHERE n.address=w.address) ORDER BY linked DESC,address''',(uid,uid))]
            choices = self.wallet_choices(db, uid)
            primary = self.primary_wallet(db, uid, choices=choices)
            packets = getattr(self.store,'public_packets',None)
            receivers = packets.wallet_preferences(db,uid) if packets else []
            transfer = self.transfer.status(db, uid)
            records = []
            for row in db.execute("SELECT * FROM identity_communities WHERE user_id=? AND archived=0 ORDER BY created DESC LIMIT 100", (uid,)):
                conv, member = self.store.member(db, uid, row["conversation_id"], False)
                if member and conv["owner_id"] == uid:
                    records.append(self.record_json(row))
        enabled = Account is not None and encode_defunct is not None
        domain,uri=self.context()
        matrix=networks.capabilities(enabled)
        runtime=getattr(self.store,'runtime',None)
        if runtime and runtime.mode=='production':
            configured=getattr(getattr(self.store,'chain',None),'runtime',None)
            protocols=getattr(getattr(self.store,'settlement',None),'protocols',{})
            matrix['scope']='configured-production'
            matrix['walletLogin']=enabled
            matrix['balanceSource']='configured-rpc'
            for row in matrix['networks']:
                cid=row['chainId'];available=bool(configured and any(a.chain_id==cid for a in configured.assets.values()))
                row.update(onchainAssets=available,assetGates=available,transactions=available,onchainPackets=any(p.kind=='packets' and p.chain_id==cid for p in protocols.values()))
                if available:row['stage']='configured-rpc'
        return {"userId": uid,"capabilities": {"walletLink": enabled,
                "walletLinkReason": "" if enabled else "未安装可选 eth-account；签名校验已禁用",
                "signatureMethod": "personal_sign", "proof": "eip191-personal-sign",
                "contractWallets": False, "communityPreparation": True, "communityControlVerification": False,
                "tapeSendEncryption": False, "transactions": False, "automaticWalletRequests": False},
                "domain": domain, "uri": uri, "challengeLifetimeSeconds": CHALLENGE_SECONDS,
                "chains": [{"chainId": k, "name": v} for k, v in CHAINS.items()],
                "networkCapabilities": matrix,
                "primaryWallet": primary, "packetReceivers": receivers, "loginWalletAddresses": choices,
                "wallets": wallets, "walletLimit":16,"linkedAddressCount":len({w['address'] for w in wallets}),"communityIdentities": records,
                "transferVerification": transfer}

    def get(self, uid, path, query):
        if path == "/api/identity/status":
            return self.status(uid)
        if path == '/api/identity/transfer-status':
            return self.transfer.scan_status(uid, query)
        self.fail("身份接口不存在", "not_found", 404)

    def link_context(self, body):
        if 'scope' not in body:
            return self.chain(body.get('chainId'))
        if body['scope'] != DUAL_LINK_SCOPE or 'chainId' in body:
            self.fail('钱包关联范围无效','invalid_request')
        return DUAL_LINK_CONTEXT

    def challenge(self, uid, body):
        self.fields(body, {"address", "chainId", "scope"})
        self.crypto()
        address, context = self.address(body.get("address")), self.link_context(body)
        dual = context == DUAL_LINK_CONTEXT
        network = f"Networks: X Layer (196), BNB Chain (56)\nScope: {DUAL_LINK_SCOPE}\n" if dual else f"Chain ID: {context}\n"
        timestamp, nonce, challenge_id = self.now(), secrets.token_hex(24), self.ident()
        expires = timestamp + CHALLENGE_SECONDS
        domain,uri=self.context()
        # Every byte is generated here. A client-supplied domain/message is never used.
        message = (f"{domain} wants you to link a wallet to your TapeCircle account:\n"
                   f"{address}\n\n"
                   "This signature only links wallet control to the current local account.\n"
                   "It does not log in, transfer assets, grant permissions, or publish content.\n\n"
                   f"URI: {uri}\nVersion: 1\n{network}"
                   f"Local Account ID: {uid}\nNonce: {nonce}\n"
                   f"Issued At: {self.iso(timestamp)}\nExpiration Time: {self.iso(expires)}\n"
                   f"Request ID: {challenge_id}")
        with self.store.transaction() as db:
            self.user(db, uid)
            current = db.execute("SELECT user_id FROM identity_wallets WHERE address=?", (address,)).fetchone()
            if current and current[0] != uid:
                self.fail("此钱包已绑定其他本地账户，请先在原账户解除", "wallet_already_linked", 409)
            self.login_owner(db,uid,address)
            if not current and db.execute('SELECT count(*) FROM identity_wallets WHERE user_id=?',(uid,)).fetchone()[0]>=16:
                self.fail('最多绑定 16 个钱包地址，请先解除不再使用的钱包','wallet_limit',409)
            db.execute("DELETE FROM identity_challenges WHERE expires<?", (timestamp - 86400,))
            db.execute("UPDATE identity_challenges SET consumed=? WHERE user_id=? AND address=? AND consumed IS NULL", (timestamp, uid, address))
            db.execute("INSERT INTO identity_challenges VALUES(?,?,?,?,?,?,?,?,NULL)",
                       (challenge_id, uid, address, context, nonce, message, timestamp, expires))
        scope = {"scope": DUAL_LINK_SCOPE, "chainIds": list(DUAL_LINK_CHAINS)} if dual else {"scope": "local-account-link", "chainId": context}
        return {"challengeId": challenge_id, "address": address, "domain": domain,
                "uri": uri, "message": message, "issuedAt": self.iso(timestamp), "expiresAt": self.iso(expires),
                "signatureMethod": "personal_sign", **scope}

    def link(self, uid, body):
        self.fields(body, {"challengeId", "signature", "address", "chainId", "scope"})
        self.crypto()
        challenge_id = self.text(body.get("challengeId"), "签名请求", 64, True)
        signature = self.text(body.get("signature"), "签名", 132, True)
        if not re.fullmatch(r"0x[0-9a-fA-F]{130}", signature):
            self.fail("仅接受标准 65 字节 EOA personal_sign 签名", "invalid_signature")
        address, context = self.address(body.get("address")), self.link_context(body)
        linked_chains = DUAL_LINK_CHAINS if context == DUAL_LINK_CONTEXT else (context,)
        chain = linked_chains[0]
        with self.store.transaction() as db:
            self.user(db, uid)
            row = db.execute("SELECT * FROM identity_challenges WHERE id=? AND user_id=?", (challenge_id, uid)).fetchone()
            if not row:
                self.fail("签名请求不存在或不属于当前账户", "invalid_challenge", 403)
            if row["consumed"] is not None:
                self.fail("此签名请求已使用，请重新准备", "challenge_used", 409)
            timestamp = self.now()
            if timestamp >= row["expires"]:
                self.fail("签名请求已过期，请重新准备", "challenge_expired", 409)
            if address != row["address"] or context != row["chain_id"]:
                self.fail("钱包地址或网络范围与签名请求不一致", "challenge_context_mismatch", 409)
            try:
                recovered = Account.recover_message(encode_defunct(text=row["message"]), signature=signature).lower()
            except Exception:
                self.fail("签名校验失败，未绑定钱包", "invalid_signature", 403)
            if recovered != address:
                self.fail("签名者不是所选钱包，未绑定钱包", "invalid_signature", 403)
            existing = db.execute("SELECT * FROM identity_wallets WHERE address=?", (address,)).fetchone()
            if existing and existing["user_id"] != uid:
                self.fail("此钱包已绑定其他本地账户，请先在原账户解除", "wallet_already_linked", 409)
            self.login_owner(db,uid,address)
            if not existing and db.execute('SELECT count(*) FROM identity_wallets WHERE user_id=?',(uid,)).fetchone()[0]>=16:
                self.fail('最多绑定 16 个钱包地址，请先解除不再使用的钱包','wallet_limit',409)
            if not existing:
                db.execute("INSERT INTO identity_wallets(address,user_id,chain_id,linked) VALUES(?,?,?,?)", (address, uid, chain, timestamp))
            else:
                db.execute('INSERT OR IGNORE INTO identity_wallet_networks(address,chain_id,linked) VALUES(?,?,?)',(address,existing['chain_id'],existing['linked']))
                db.execute("UPDATE identity_wallets SET chain_id=?,linked=?,proof_kind='eip191-personal-sign' WHERE address=? AND user_id=?", (chain, timestamp, address, uid))
            db.executemany('INSERT INTO identity_wallet_networks(address,chain_id,linked) VALUES(?,?,?) ON CONFLICT(address,chain_id) DO UPDATE SET linked=excluded.linked',
                           ((address,cid,timestamp) for cid in linked_chains))
            # BEGIN IMMEDIATE serializes consume and unique insertion across requests.
            db.execute("UPDATE identity_challenges SET consumed=? WHERE id=? AND consumed IS NULL", (timestamp, challenge_id))
            records = {r['chain_id']:self.wallet_json(r) for r in db.execute('''SELECT w.address,w.proof_kind,n.chain_id,n.linked,n.gate_enabled
                FROM identity_wallets w JOIN identity_wallet_networks n ON n.address=w.address WHERE w.address=?''',(address,))}
        self.store.changed()
        result = {"ok": True, "wallet": records[chain]}
        if context == DUAL_LINK_CONTEXT:
            result["wallets"] = [records[cid] for cid in linked_chains]
        return result

    def network_preference(self,uid,body):
        self.fields(body,{'address','chainId','participate'})
        target,chain=self.address(body.get('address')),self.chain(body.get('chainId'))
        if not isinstance(body.get('participate'),bool):self.fail('请选择是否参与持仓验证','invalid_request')
        with self.store.transaction() as db:
            row=db.execute('SELECT * FROM identity_wallets WHERE address=? AND user_id=?',(target,uid)).fetchone()
            if not row:self.fail('钱包不属于当前账号','wallet_not_linked',403)
            db.execute('INSERT OR IGNORE INTO identity_wallet_networks(address,chain_id,linked) VALUES(?,?,?)',(target,row['chain_id'],row['linked']))
            if not db.execute('UPDATE identity_wallet_networks SET gate_enabled=? WHERE address=? AND chain_id=?',(int(body['participate']),target,chain)).rowcount:
                self.fail('请先签名关联该网络','network_not_linked',409)
        self.store.changed()
        return {'ok':True,'address':target,'chainId':chain,'participatesInGates':body['participate']}

    def eligibility(self,uid,body):
        self.fields(body,{'conversationId'})
        cid=self.text(body.get('conversationId'),'社区',64,True)
        with self.store.connect() as db:
            conv=self.store.conversation(db,cid)
            if conv['kind']=='dm':self.fail('私聊不使用持仓验证','invalid_request')
            import json
            rule=json.loads(conv['rule'])
        result=self.store.chain.eligibility_for_rule(uid,rule)
        return {'conversationId':cid,**result,'scope':'current-account-only'}

    def login_owner(self,db,uid,address):
        """An identity-only login is already owned, even without network links."""
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_subjects'").fetchone():
            login=db.execute("SELECT user_id FROM auth_subjects WHERE provider='wallet' AND subject=?",(address,)).fetchone()
            if login and login['user_id']!=uid:
                self.fail('此钱包已用于另一个账号登录，请先在原账号解除','wallet_already_linked',409)

    def unlink_in_transaction(self,db,uid,address):
        """Remove an owned login/network identity inside the caller's transaction."""
        owned=db.execute('SELECT 1 FROM identity_wallets WHERE address=? AND user_id=?',(address,uid)).fetchone()
        has_auth=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_subjects'").fetchone()
        credential=db.execute("SELECT 1 FROM auth_subjects WHERE provider='wallet' AND subject=? AND user_id=?",(address,uid)).fetchone() if has_auth else None
        if not owned and not credential:
            return False
        packets=getattr(self.store,'public_packets',None)
        if packets:packets.assert_wallet_mutable(db,uid,address)
        embedded=getattr(self.store,'embedded_auth',None)
        if embedded and hasattr(embedded,'wallet_unlinked'):
            embedded.wallet_unlinked(db,uid,address)
        if has_auth:
            person=db.execute('SELECT handle,password_hash FROM users WHERE id=?',(uid,)).fetchone()
            alternative=db.execute("SELECT 1 FROM auth_subjects WHERE user_id=? AND NOT(provider='wallet' AND subject=?)",(uid,address)).fetchone()
            other_wallet=Account is not None and db.execute("SELECT 1 FROM identity_wallets WHERE user_id=? AND address<>? AND proof_kind='eip191-personal-sign' LIMIT 1",(uid,address)).fetchone()
            local_demo=(getattr(getattr(self.store,'runtime',None),'mode','local')=='local' and person['handle'] in ('builder','mia','lin'))
            if credential and not person['password_hash'] and not alternative and not other_wallet and not local_demo:
                self.fail('这是当前账号唯一的登录方式，请先设置另一种登录方式','last_login_method',409)
            db.execute("DELETE FROM auth_subjects WHERE provider='wallet' AND subject=? AND user_id=?",(address,uid))
            db.execute("UPDATE auth_flows SET consumed=? WHERE kind='wallet' AND subject=? AND consumed IS NULL",(self.now(),address))
        db.execute("DELETE FROM identity_wallets WHERE address=? AND user_id=?", (address, uid))
        db.execute('DELETE FROM identity_primary_wallets WHERE address=? AND user_id=?', (address, uid))
        # A previously opened signing window must not undo a later unlink.
        db.execute("UPDATE identity_challenges SET consumed=? WHERE user_id=? AND address=? AND consumed IS NULL", (self.now(), uid, address))
        return True

    def unlink(self, uid, body):
        self.fields(body, {"address"})
        address = self.address(body.get("address"))
        with self.store.transaction() as db:
            self.user(db, uid)
            if (not db.execute('SELECT 1 FROM identity_wallets WHERE address=? AND user_id=?',(address,uid)).fetchone()
                    and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_subjects'").fetchone()
                    and db.execute("SELECT 1 FROM auth_subjects WHERE provider='wallet' AND subject=? AND user_id=?",(address,uid)).fetchone()):
                self.fail('请在最近登录后进入账号安全，确认解除此钱包登录方式','recent_login_required',403)
            removed=self.unlink_in_transaction(db,uid,address)
        if removed:self.store.changed()
        return {"ok": True, "scope": "local-account-unlink", "onChainOperation": False}

    def container(self, value, chain):
        value = self.text(value, "容器地址或链上名字", 100, True).lower()
        if re.fullmatch(r"0x[0-9a-f]{40}", value):
            return self.address(value)
        match = re.fullmatch(r"([1-9][0-9]*)(?:\.([23]))?\.(0|[1-9][0-9]*)(?:\.tape)?", value)
        if not match or int(match[1]) > 10**18 or int(match[3]) > 10**9:
            self.fail("请输入容器地址或规范链上名字，例如 4246.0.tape、1.2.344.tape", "invalid_container")
        expected_area = {56: None, 196: "2", 8453: "3"}[chain]
        if match[2] != expected_area:
            self.fail("链上名字的区号与所选链不一致", "container_chain_mismatch")
        return f"{match[1]}.{(match[2] + '.') if match[2] else ''}{match[3]}.tape"

    def prepare(self, uid, body):
        self.fields(body, {"conversationId", "container", "chainId", "scope"})
        cid = self.text(body.get("conversationId"), "社区", 64, True)
        chain = self.chain(body.get("chainId"))
        container = self.container(body.get("container"), chain)
        scope = self.text(body.get("scope", "community-identity"), "用途", 40, True)
        if scope not in SCOPES:
            self.fail("不支持此社区身份用途", "invalid_scope")
        with self.store.transaction() as db:
            self.owner(db, uid, cid)
            existing = db.execute("SELECT * FROM identity_communities WHERE conversation_id=? AND container=? AND chain_id=? AND scope=?", (cid, container, chain, scope)).fetchone()
            if existing:
                db.execute("UPDATE identity_communities SET archived=0,user_id=? WHERE id=?", (uid, existing["id"]))
                record_id = existing["id"]
            else:
                if db.execute("SELECT count(*) FROM identity_communities WHERE user_id=? AND archived=0", (uid,)).fetchone()[0] >= 100:
                    self.fail("最多保留 100 条待核验社区身份", "identity_limit", 409)
                record_id = self.ident()
                db.execute("INSERT INTO identity_communities VALUES(?,?,?,?,?,?,?,0)", (record_id, uid, cid, container, chain, scope, self.now()))
            record = self.record_json(db.execute("SELECT * FROM identity_communities WHERE id=?", (record_id,)).fetchone())
        self.store.changed()
        return {"ok": True, "identity": record}

    def archive(self, uid, body):
        self.fields(body, {"id"})
        record_id = self.text(body.get("id"), "身份记录", 64, True)
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM identity_communities WHERE id=? AND user_id=? AND archived=0", (record_id, uid)).fetchone()
            if not row:
                self.fail("身份准备记录不存在", "not_found", 404)
            self.owner(db, uid, row["conversation_id"])
            db.execute("UPDATE identity_communities SET archived=1 WHERE id=?", (record_id,))
        self.store.changed()
        return {"ok": True}

    def post(self, uid, path, body):
        routes = {"challenge": self.challenge, "link": self.link, "unlink": self.unlink,
                  "prepare": self.prepare, "records/archive": self.archive,
                  "wallet-network":self.network_preference,"eligibility":self.eligibility,
                  "primary-wallet":self.set_primary_wallet,"transfer-challenge":self.transfer.prepare,
                  "transfer-verify":self.transfer.verify,"transfer-cancel":self.transfer.cancel,
                  "transfer-unlink":self.transfer.unlink}
        action = routes.get(path.removeprefix("/api/identity/")) if path.startswith("/api/identity/") else None
        if action:
            return action(uid, body)
        self.fail("身份接口不存在", "not_found", 404)
