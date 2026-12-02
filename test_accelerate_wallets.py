
import http.cookiejar
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from eth_account import Account
from eth_account.messages import encode_defunct

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


class WalletProofFlow(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.TemporaryDirectory()
        self.addCleanup(self.data.cleanup)
        self.store = server.AppStore(Path(self.data.name), seed=False)
        self.http = server.LocalHTTPServer(("127.0.0.1", 0), self.store)
        self.origin = f"http://127.0.0.1:{self.http.server_port}"
        self.worker = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop)
        self.client = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        self.csrf = None

    def stop(self):
        self.http.shutdown()
        self.http.server_close()
        self.worker.join(timeout=2)

    def request(self, path, body=None, *, status=200):
        headers = {"Accept": "application/json"}
        raw = None
        if body is not None:
            headers.update({"Content-Type": "application/json", "Origin": self.origin})
            if self.csrf:
                headers["X-CSRF-Token"] = self.csrf
            raw = json.dumps(body).encode()
        request = urllib.request.Request(self.origin + path, data=raw, headers=headers)
        try:
            response = self.client.open(request, timeout=8)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            self.assertEqual(response.code, status, path)
            return json.load(response)

    @staticmethod
    def sign(wallet, message):
        proof = wallet.sign_message(encode_defunct(text=message))
        return "0x" + bytes(proof.signature).hex()

    def test_two_proven_wallets_share_an_account(self):
        first, second = Account.create(), Account.create()
        login = self.request("/api/auth/wallet/challenge",
                             {"address": first.address, "chainId": 196, "purpose": "chain-login"})
        session = self.request("/api/auth/wallet/verify",
                               {"flowId": login["flowId"], "signature": self.sign(first, login["message"])})
        self.csrf = session["csrf"]
        uid = session["user"]["id"]

        request = {"address": second.address, "chainId": 196}
        challenge = self.request("/api/identity/challenge", request)
        proof = {**request, "challengeId": challenge["challengeId"]}
        self.request("/api/identity/link",
                     {**proof, "signature": self.sign(first, challenge["message"])}, status=403)
        signed = {**proof, "signature": self.sign(second, challenge["message"])}
        self.request("/api/identity/link", signed)
        self.request("/api/identity/link", signed, status=409)

        identity = self.request("/api/identity/status")
        self.assertEqual(identity["userId"], uid)
        self.assertEqual(
            {row["address"] for row in identity["wallets"] if row["chainId"] == 196},
            {first.address.lower(), second.address.lower()},
        )
        self.assertEqual({row["address"] for row in self.store.chain.wallets(uid)},
                         {first.address.lower(), second.address.lower()})
        with self.store.connect() as db:
            columns = {row["name"] for table in ("identity_wallets", "identity_wallet_networks", "identity_primary_wallets")
                       for row in db.execute(f"PRAGMA table_info({table})")}
        self.assertEqual(columns, {"address", "user_id", "chain_id", "linked", "proof_kind", "gate_enabled"})


if __name__ == "__main__":
    unittest.main()

