"""End-to-end tests for the Cocktail Competition web app."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from db import extract_word_cloud
from qr import make_qr_matrix, make_qr_svg
from server import create_server


class CocktailAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.server, self.ctx = create_server(
            host="127.0.0.1",
            port=0,
            data_dir=Path(self.tmp.name),
            admin_pin="9999",
        )
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, path: str, method: str = "GET", body=None, pin: str = ""):
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if pin:
            headers["X-Admin-Pin"] = pin
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                if "application/json" in ctype:
                    return resp.status, json.loads(raw.decode("utf-8"))
                return resp.status, raw.decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_qr_generation(self) -> None:
        matrix = make_qr_matrix("https://example-party.trycloudflare.com/vote")
        self.assertGreaterEqual(len(matrix), 21)
        status, svg = self._req("/api/qr.svg?url=https://example.com/vote")
        self.assertEqual(status, 200)
        self.assertIn("<svg", svg)
        self.assertIn("<rect", svg)

    def test_word_cloud_extraction(self) -> None:
        wc = extract_word_cloud([
            "Very smoky and citrusy!",
            "Smoky, balanced, citrusy finish",
            "The drink was really smooth and smoky",
        ])
        words = {item["word"]: item["count"] for item in wc}
        self.assertEqual(words["smoky"], 3)
        self.assertEqual(words["citrusy"], 2)
        self.assertNotIn("the", words)
        self.assertNotIn("very", words)

    def test_full_competition_flow(self) -> None:
        # 1. Default categories seeded
        status, state = self._req("/api/state")
        self.assertEqual(status, 200)
        cat_names = [c["name"] for c in state["categories"]]
        self.assertEqual(cat_names, ["Inventiveness", "Taste", "Presentation"])
        self.assertNotIn("results", state)

        # 2. Admin auth required
        status, _ = self._req("/api/admin/categories", method="POST", body={"name": "Vibe"})
        self.assertEqual(status, 401)
        status, new_cat = self._req(
            "/api/admin/categories", method="POST", body={"name": "Vibe"}, pin="9999"
        )
        self.assertEqual(status, 201)

        # 3. Add two cocktails (one with a tiny PNG upload)
        tiny_png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
        s1, c1 = self._req(
            "/api/admin/cocktails",
            method="POST",
            body={
                "name": "Smoked Negroni",
                "maker": "Sam",
                "description": "Mezcal, Campari, vermouth",
                "image_data": f"data:image/png;base64,{tiny_png}",
            },
            pin="9999",
        )
        self.assertEqual(s1, 201)
        self.assertTrue(c1["image_path"].startswith("/uploads/"))

        s2, c2 = self._req(
            "/api/admin/cocktails",
            method="POST",
            body={"name": "Yuzu Spritz", "maker": "Jo", "description": "Yuzu, gin, prosecco"},
            pin="9999",
        )
        self.assertEqual(s2, 201)

        # 4. Submit votes
        cat_ids = [c["id"] for c in self._req("/api/state")[1]["categories"]]
        # Guest 1 gives Smoked Negroni high Presentation/Inventiveness, Yuzu Spritz top Taste
        s, _ = self._req(
            "/api/vote",
            method="POST",
            body={
                "cocktail_id": c1["id"],
                "voter_token": "guest-1",
                "voter_name": "Alex",
                "scores": {str(cat_ids[0]): 5, str(cat_ids[1]): 3, str(cat_ids[2]): 5, str(cat_ids[3]): 4},
                "notes": "smoky dramatic rosemary",
            },
        )
        self.assertEqual(s, 200)

        s, _ = self._req(
            "/api/vote",
            method="POST",
            body={
                "cocktail_id": c2["id"],
                "voter_token": "guest-1",
                "voter_name": "Alex",
                "scores": {str(cat_ids[0]): 4, str(cat_ids[1]): 5, str(cat_ids[2]): 4, str(cat_ids[3]): 5},
                "notes": "bright citrusy refreshing",
            },
        )
        self.assertEqual(s, 200)

        # Out-of-bounds score rejected
        s_bad, _ = self._req(
            "/api/vote",
            method="POST",
            body={
                "cocktail_id": c2["id"],
                "voter_token": "guest-2",
                "scores": {str(cat_ids[0]): 6, str(cat_ids[1]): 5, str(cat_ids[2]): 4, str(cat_ids[3]): 5},
            },
        )
        self.assertEqual(s_bad, 400)

        # 5. Close voting and switch TV to reveal
        s_set, _ = self._req(
            "/api/admin/settings",
            method="PATCH",
            body={"voting_open": False, "tv_mode": "reveal"},
            pin="9999",
        )
        self.assertEqual(s_set, 200)

        # Voting while closed returns 403
        s_closed, _ = self._req(
            "/api/vote",
            method="POST",
            body={
                "cocktail_id": c1["id"],
                "voter_token": "guest-2",
                "scores": {str(cid): 4 for cid in cat_ids},
            },
        )
        self.assertEqual(s_closed, 403)

        # 6. Public state now includes results: overall winner & category winners
        _, final_state = self._req("/api/state")
        res = final_state["results"]
        self.assertEqual(res["overall_winners"][0]["name"], "Yuzu Spritz")
        cat_win_map = {cw["category_name"]: cw["winners"][0]["name"] for cw in res["category_winners"]}
        self.assertEqual(cat_win_map["Inventiveness"], "Smoked Negroni")
        self.assertEqual(cat_win_map["Taste"], "Yuzu Spritz")
        self.assertEqual(cat_win_map["Presentation"], "Smoked Negroni")
        self.assertEqual(cat_win_map["Vibe"], "Yuzu Spritz")

        # Word clouds populated
        negroni = [c for c in res["all_cocktails"] if c["id"] == c1["id"]][0]
        self.assertTrue(any(w["word"] == "smoky" for w in negroni["word_cloud"]))

        # 7. Delete cocktail removes uploaded image
        img_file = Path(self.tmp.name) / "uploads" / Path(c1["image_path"]).name
        self.assertTrue(img_file.exists())
        s_del, _ = self._req(f"/api/admin/cocktails/{c1['id']}", method="DELETE", pin="9999")
        self.assertEqual(s_del, 200)
        self.assertFalse(img_file.exists())


if __name__ == "__main__":
    unittest.main()
