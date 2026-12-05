"""End-to-end tests for the Cocktail Competition web app."""

from __future__ import annotations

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
from qr import make_qr_matrix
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
        from qr import _format_bits

        matrix = make_qr_matrix("https://example-party.trycloudflare.com/vote")
        size = len(matrix)
        self.assertGreaterEqual(size, 21)
        # Dark module must remain 1
        self.assertEqual(matrix[size - 8][8], 1)
        # Format info copies must match each other and a valid ECC-L format word (MSB->LSB)
        copy1 = [matrix[8][c] for c in (0, 1, 2, 3, 4, 5, 7, 8)] + [matrix[r][8] for r in (7, 5, 4, 3, 2, 1, 0)]
        copy2 = [matrix[size - 1 - k][8] for k in range(7)] + [matrix[8][size - 8 + k] for k in range(8)]
        self.assertEqual(copy1, copy2)
        val = sum(bit << (14 - i) for i, bit in enumerate(copy1))
        self.assertIn(val, [_format_bits(m) for m in range(8)])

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
        status, _ = self._req(
            "/api/admin/categories", method="POST", body={"name": "Vibe"}, pin="9999"
        )
        self.assertEqual(status, 201)

        # 3. Add two cocktails (one via admin, one via public guest endpoint)
        s1, c1 = self._req(
            "/api/admin/cocktails",
            method="POST",
            body={
                "name": "Smoked Negroni",
                "maker": "Sam",
                "description": "Mezcal, Campari, vermouth",
            },
            pin="9999",
        )
        self.assertEqual(s1, 201)

        s2, c2 = self._req(
            "/api/cocktails",
            method="POST",
            body={
                "name": "Yuzu Spritz",
                "maker": "Jo",
                "description": "Yuzu, soda, rosemary",
                "has_alcohol": False,
            },
        )
        self.assertEqual(s2, 201)
        self.assertTrue(c1["has_alcohol"])
        self.assertFalse(c2["has_alcohol"])

        # Toggle has_alcohol via PATCH and restore
        s_patch, c2_patched = self._req(
            f"/api/admin/cocktails/{c2['id']}",
            method="PATCH",
            body={"has_alcohol": True},
            pin="9999",
        )
        self.assertEqual(s_patch, 200)
        self.assertTrue(c2_patched["has_alcohol"])
        self._req(
            f"/api/admin/cocktails/{c2['id']}",
            method="PATCH",
            body={"has_alcohol": False},
            pin="9999",
        )

        # 4. Submit votes (multiple guests so superlatives trigger)
        cat_ids = [c["id"] for c in self._req("/api/state")[1]["categories"]]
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
                "cocktail_id": c1["id"],
                "voter_token": "guest-2",
                "voter_name": "Morgan",
                "scores": {str(cat_ids[0]): 2, str(cat_ids[1]): 2, str(cat_ids[2]): 2, str(cat_ids[3]): 2},
                "notes": "too bitter",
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

        s, _ = self._req(
            "/api/vote",
            method="POST",
            body={
                "cocktail_id": c2["id"],
                "voter_token": "guest-2",
                "voter_name": "Morgan",
                "scores": {str(cat_ids[0]): 4, str(cat_ids[1]): 5, str(cat_ids[2]): 4, str(cat_ids[3]): 4},
                "notes": "crisp yuzu",
            },
        )
        self.assertEqual(s, 200)

        # Missing voter_name rejected
        s_noname, _ = self._req(
            "/api/vote",
            method="POST",
            body={
                "cocktail_id": c2["id"],
                "voter_token": "guest-3",
                "scores": {str(cat_ids[0]): 4, str(cat_ids[1]): 5, str(cat_ids[2]): 4, str(cat_ids[3]): 5},
            },
        )
        self.assertEqual(s_noname, 400)

        # Voting or crowning your own cocktail is forbidden (case-insensitive)
        s_self_vote, _ = self._req(
            "/api/vote",
            method="POST",
            body={
                "cocktail_id": c1["id"],
                "voter_token": "maker-sam",
                "voter_name": " sam ",
                "scores": {str(cat_ids[0]): 5, str(cat_ids[1]): 5, str(cat_ids[2]): 5, str(cat_ids[3]): 5},
            },
        )
        self.assertEqual(s_self_vote, 403)
        s_self_crown, _ = self._req(
            "/api/crown",
            method="POST",
            body={"cocktail_id": c1["id"], "voter_token": "maker-sam", "voter_name": "Sam"},
        )
        self.assertEqual(s_self_crown, 403)

        # Out-of-bounds score rejected
        s_bad, _ = self._req(
            "/api/vote",
            method="POST",
            body={
                "cocktail_id": c2["id"],
                "voter_token": "guest-3",
                "voter_name": "Taylor",
                "scores": {str(cat_ids[0]): 6, str(cat_ids[1]): 5, str(cat_ids[2]): 4, str(cat_ids[3]): 5},
            },
        )
        self.assertEqual(s_bad, 400)

        # Personal crown (one per voter, moves on re-crown)
        s_c1, _ = self._req("/api/crown", method="POST", body={"cocktail_id": c1["id"], "voter_token": "guest-1", "voter_name": "Alex"})
        self.assertEqual(s_c1, 200)
        s_c2, _ = self._req("/api/crown", method="POST", body={"cocktail_id": c2["id"], "voter_token": "guest-1", "voter_name": "Alex"})
        self.assertEqual(s_c2, 200)
        s_c3, _ = self._req("/api/crown", method="POST", body={"cocktail_id": c2["id"], "voter_token": "guest-2", "voter_name": "Morgan"})
        self.assertEqual(s_c3, 200)
        _, my_g1 = self._req("/api/my-votes?voter_token=guest-1")
        self.assertEqual(my_g1["crown_cocktail_id"], c2["id"])

        # 5. Close voting & guest submissions, set neon theme + step 4 reveal
        s_set, updated_settings = self._req(
            "/api/admin/settings",
            method="PATCH",
            body={"voting_open": False, "guest_submissions": False, "tv_mode": "reveal", "tv_theme": "neon", "reveal_step": 4},
            pin="9999",
        )
        self.assertEqual(s_set, 200)
        self.assertEqual(updated_settings["tv_theme"], "neon")
        self.assertEqual(updated_settings["reveal_step"], 4)

        # Guest cocktail submission while locked returns 403
        s_locked, _ = self._req(
            "/api/cocktails",
            method="POST",
            body={"name": "Late Entry", "maker": "Pat"},
        )
        self.assertEqual(s_locked, 403)

        # Voting while closed returns 403
        s_closed, _ = self._req(
            "/api/vote",
            method="POST",
            body={
                "cocktail_id": c1["id"],
                "voter_token": "guest-3",
                "voter_name": "Taylor",
                "scores": {str(cid): 4 for cid in cat_ids},
            },
        )
        self.assertEqual(s_closed, 403)

        # 6. Public state now includes results + recent_activity + superlatives
        _, final_state = self._req("/api/state")
        self.assertEqual(final_state["total_voters"], 2)
        self.assertGreaterEqual(len(final_state["recent_activity"]), 4)
        res = final_state["results"]
        self.assertEqual(res["overall_winners"][0]["name"], "Yuzu Spritz")
        cat_win_map = {cw["category_name"]: cw["winners"][0]["name"] for cw in res["category_winners"]}
        self.assertEqual(cat_win_map["Taste"], "Yuzu Spritz")
        awards = {sup["award"]: sup["cocktail_name"] for sup in res["superlatives"]}
        self.assertEqual(awards["Most Divisive"], "Smoked Negroni")
        self.assertEqual(awards["Crowd Pleaser"], "Yuzu Spritz")
        self.assertEqual(awards["People's Crown"], "Yuzu Spritz")

        # Word clouds populated
        negroni = [c for c in res["all_cocktails"] if c["id"] == c1["id"]][0]
        self.assertTrue(any(w["word"] == "smoky" for w in negroni["word_cloud"]))

        # 7. Delete cocktail
        s_del, _ = self._req(f"/api/admin/cocktails/{c1['id']}", method="DELETE", pin="9999")
        self.assertEqual(s_del, 200)


if __name__ == "__main__":
    unittest.main()
