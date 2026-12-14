"""生僻字 → 内嵌矢量字形（render_html.js 的预取 + 编辑器的 rareGlyphs）。

iOS 系统字体没有 U+20000 起的扩展区汉字，公众号里会显示成方框；编辑器把它们换成
GlyphWiki 字形的 <svg>。测试用预先放好的字形缓存加 WEIWUMING_GLYPH_OFFLINE=1，不联网。
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "scripts" / "render_html.js"
EDITOR = ROOT / "assets" / "editor-index.html"

RARE = "𨘡"  # U+28621
RARE2 = "𠀋"  # U+2000B
GLYPH = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 200" width="200" height="200">'
    '<g fill="black"><path d="M 10.04 20.96 L 30.5 40.123456 L 60 80 Z"/></g></svg>'
)

ARTICLE = (
    f">>> 编者按：生僻字「{RARE}」测试。\n<<<\n\n"
    f"正文：天地「{RARE}」然，又见「{RARE2}」。\n\n"
    "---[note]\n\n- 测试来源。\n\n---[/note]\n\n"
    "---[bio-title:作者简介]\n\n[bio:测试作者。]\n\n---[/bio]\n\n"
    "---[reading-title:延伸阅读]\n\n[reading-book:测试书|测试作者||]\n\n---[/reading]\n\n"
    "[staff:测试作者|编辑]\n\n[staff:春生、|审校]\n\n"
    "---[follow]\n\n东亚视角 全球视野\n\n---[/follow]\n"
)


class RareGlyphTests(unittest.TestCase):
    def render(self, cache: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], str]:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            cache_dir = folder / "glyphs"
            cache_dir.mkdir()
            for name, body in cache.items():
                (cache_dir / name).write_text(body, encoding="utf-8")
            source = folder / "article.md"
            source.write_text(ARTICLE, encoding="utf-8")
            env = dict(os.environ, WEIWUMING_GLYPH_CACHE=str(cache_dir), WEIWUMING_GLYPH_OFFLINE="1")
            result = subprocess.run(
                ["node", str(RENDERER), str(source), "--editor", str(EDITOR)],
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                check=False,
                env=env,
            )
            html_file = folder / "article.html"
            html = html_file.read_text(encoding="utf-8") if html_file.exists() else ""
            return result, html

    def test_cached_glyphs_become_current_color_svg(self):
        result, html = self.render({"u28621-g.svg": GLYPH, "u2000b-g.404": "", "u2000b.svg": GLYPH})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(html.count(f'aria-label="{RARE}"'), 2)
        self.assertEqual(html.count(f'aria-label="{RARE2}"'), 1, "没有大陆字形时退回通用字形")
        self.assertIn('fill="currentColor"', html)
        self.assertIn('<path fill="currentColor" d="M 10 21 L 30.5 40.1 L 60 80 Z">', html)
        self.assertNotIn(RARE, html.replace(f'aria-label="{RARE}"', ""), "正文里不再留原字")
        self.assertIn("3 处生僻字转为矢量字形", result.stdout)
        self.assertNotIn("没取到矢量字形", result.stdout)

    def test_missing_glyph_keeps_text_and_warns_without_failing(self):
        result, html = self.render({"u28621-g.svg": GLYPH})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"生僻字「{RARE2}」没取到矢量字形", result.stdout)
        self.assertIn(f"「{RARE2}」", html)
        self.assertEqual(html.count("<svg"), 2)


if __name__ == "__main__":
    unittest.main()
