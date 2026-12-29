"""Check local navigation and reproduce the README diagrams without internet access."""

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
SVG = "{http://www.w3.org/2000/svg}"


class DocumentationTests(unittest.TestCase):
    def test_local_files_and_section_links(self):
        for document in (ROOT / "README.md", *DOCS.glob("*.md")):
            text = document.read_text(encoding="utf-8")
            for target in re.findall(r"\]\(([^)\s]+)\)", text):
                url = urlsplit(target)
                if url.scheme or url.netloc:
                    continue
                path = (document.parent / url.path).resolve() if url.path else document
                with self.subTest(document=document.name, target=target):
                    self.assertTrue(path.is_relative_to(ROOT) and path.exists())
                    if url.fragment:
                        titles = re.findall(
                            r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.MULTILINE
                        )
                        anchors = {title.lower().replace(" ", "-") for title in titles}
                        self.assertIn(url.fragment, anchors)

    def test_every_diagram_is_linked_and_matches_the_generator(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        files = sorted((DOCS / "figures").glob("*.svg"))
        self.assertTrue(files)
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            (tmp / "tools").mkdir()
            script = tmp / "tools/draw.py"
            shutil.copyfile(ROOT / "tools/draw.py", script)
            subprocess.run([sys.executable, "-I", "-B", script], check=True, timeout=20)
            expected = tmp / "docs/figures"
            self.assertEqual({p.name for p in files}, {p.name for p in expected.glob("*.svg")})
            for figure in files:
                with self.subTest(figure=figure.name):
                    self.assertIn(f"](docs/figures/{figure.name})", readme)
                    self.assertEqual(figure.read_bytes(), (expected / figure.name).read_bytes())
                    svg = ElementTree.parse(figure).getroot()
                    self.assertEqual(svg.tag, SVG + "svg")
                    self.assertTrue(svg.findtext(SVG + "title"))
                    self.assertTrue(svg.findtext(SVG + "desc"))
                    self.assertIsNone(svg.find(".//" + SVG + "script"))
