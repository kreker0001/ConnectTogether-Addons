import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mirror


class MirrorTests(unittest.TestCase):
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
