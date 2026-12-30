import hashlib
import json
import tempfile
import unittest
from urllib.error import HTTPError
from pathlib import Path
from unittest.mock import patch

import mirror


class MirrorTests(unittest.TestCase):
    def test_pause_resume_and_http_errors(self):
        def entry(name):
            digest = hashlib.sha256(json.dumps({"id": name}).encode()).hexdigest()
            return dict(id=name, version="1", sha256=digest)

        catalog = {"addons": [entry("first"), entry("second")]}
        status = None

        def reply(url):
            if url.endswith("/api/addons"):
                return json.dumps(catalog).encode()
            name = url.split("/")[-2]
            if name == "first" and status:
                raise HTTPError(url, status, "unavailable", {}, None)
            return json.dumps({"id": name}).encode()

        with tempfile.TemporaryDirectory() as root, patch("sys.argv", ["mirror", "--root", root]), \
                patch.object(mirror, "get", side_effect=reply):
            readme = Path(root) / "README.md"
            readme.write_text(mirror.START + mirror.END)
            folder = Path(root) / "addons"
            mirror.main()
            catalog["overview"] = [dict(addonId="first", version="1", paused=True)]
            status = 500  # Known pauses must not request the manifest at all.
            mirror.main()
            self.assertFalse((folder / "first").exists())
            self.assertNotIn("addons/first", readme.read_text())
            self.assertTrue((folder / "second" / "addon.json").exists())
            catalog["overview"][0]["version"] = "0"
            status = None
            mirror.main()
            self.assertTrue((folder / "first" / "addon.json").exists())
            before = readme.read_bytes()
            status = 500
            with self.assertRaises(HTTPError):
                mirror.main()
            self.assertEqual(before, readme.read_bytes())
            self.assertTrue((folder / "first" / "addon.json").exists())
            status = 423
            catalog["addons"].append(entry("third"))
            mirror.main()
            self.assertFalse((folder / "first").exists())
            self.assertIn("addons/third", readme.read_text())
            self.assertTrue((folder / "third" / "addon.json").exists())

    def test_card_files_follow_the_approved_manifest(self):
        manifest = b'{"id":"sample"}'
        description = "Сервер для друзей".encode()
        png = b"png bytes" * 10000  # A wide banner exceeds the legacy 48 KiB limit.
        entry = dict(id="sample", sha256=hashlib.sha256(manifest).hexdigest(),
                     descriptionSha256=hashlib.sha256(description).hexdigest(),
                     avatarSha256=hashlib.sha256(png).hexdigest())
        files = {"addon.json": manifest, "description.txt": description, "avatar.png": png}

        def reply(url):
            if url.endswith("/api/addons"):
                return json.dumps({"addons": [entry]}).encode()
            return files[url.rsplit("/", 1)[1]]

        with tempfile.TemporaryDirectory() as root, patch("sys.argv", ["mirror", "--root", root]), \
                patch.object(mirror, "get", side_effect=reply):
            (Path(root) / "README.md").write_text(mirror.START + mirror.END)
            folder = Path(root) / "addons" / "sample"
            self.assertEqual(0, mirror.main())
            for name, content in files.items():
                self.assertEqual(content, (folder / name).read_bytes())
            files["avatar.png"] = b"modified"
            with self.assertRaises(SystemExit):
                mirror.main()
            self.assertEqual(png, (folder / "avatar.png").read_bytes())
            entry.update(avatarSha256=None, descriptionSha256=None)
            self.assertEqual(0, mirror.main())
            self.assertEqual(["addon.json"], [f.name for f in folder.iterdir()])


if __name__ == "__main__":
    unittest.main()
