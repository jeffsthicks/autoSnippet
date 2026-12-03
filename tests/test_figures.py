from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer import figures


SNIPPET = b'%label:"fig:sample"\n\\begin{tikzpicture}\\draw (0,0) -- (1,1);\\end{tikzpicture}\n'
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"/>'


class FigureTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.source = self.root / "tags/fig_sample.tex"
        self.source.parent.mkdir()
        self.source.write_bytes(SNIPPET)
        self.svg = self.root / "tags/figures/sample.svg"
        self.preamble = self.root / "macros.tex"
        self.preamble.write_bytes(b"% first preamble\n")

    def render(self, **options):
        return figures.render(self.root, preambles=["macros.tex"], **options)

    @patch.object(figures, "compile_svg", return_value=SVG)
    def test_reuses_saved_svg_and_refreshes_it_when_preamble_or_tikz_changes(self, compile_svg):
        report, = self.render()
        self.assertEqual(report["status"], "rendered")
        self.assertEqual(report["source_id"], "fig:sample")
        original_svg = self.svg.read_bytes()
        self.assertIn(figures.CAPTION_FREE, original_svg)
        self.assertEqual(self.render()[0]["status"], "up_to_date")
        compile_svg.assert_called_once()
        self.assertEqual(self.svg.read_bytes(), original_svg)

        self.preamble.write_bytes(b"% changed preamble\n")
        self.assertEqual(self.render()[0]["status"], "rendered")
        self.assertNotEqual(self.svg.read_bytes(), original_svg)
        self.assertEqual(self.source.read_bytes(), SNIPPET)

        source = SNIPPET.replace(b"(1,1)", b"(2,1)")
        self.source.write_bytes(source)
        self.assertEqual(self.render()[0]["status"], "rendered")
        self.assertEqual(compile_svg.call_args.args[0], source)

    @patch.object(figures, "compile_svg", side_effect=[ValueError("TeX failed"), SVG])
    def test_preserves_existing_asset_and_continues_after_failed_forced_build(self, compile_svg):
        self.svg.parent.mkdir()
        self.svg.write_bytes(SVG)
        self.assertEqual(self.render()[0]["status"], "existing")
        compile_svg.assert_not_called()

        diagram = self.source.with_name("dig_test.tex")
        diagram.write_bytes(b"\\begin{tikzcd} A \\arrow[r] & B \\end{tikzcd}")
        report = self.render(sources=[self.source, diagram], force=True)
        self.assertEqual([item["status"] for item in report], ["error", "rendered"])
        self.assertEqual(report[1]["svg"], "tags/diagrams/test.svg")
        self.assertEqual(self.svg.read_bytes(), SVG)

    @patch.object(figures, "compile_svg")
    def test_ignores_tikz_in_comments(self, compile_svg):
        self.source.write_bytes(b"% \\begin{tikzpicture}\nA figure caption.\n")
        self.assertEqual(self.render()[0]["status"], "skipped")
        compile_svg.assert_not_called()

    def test_reader_uses_caption_free_previews_for_figures_with_captions(self):
        source = r"\begin{figure}\caption[Short {title [with brackets]}]{Drawn in {\emph{HTML}}}\label{fig:demo}\end{figure}"
        self.assertEqual(figures.figure_source(source.encode()),
                         rb"\begin{figure}\label{fig:demo}\end{figure}")
        with self.assertRaisesRegex(ValueError, "regenerated"):
            figures.reader_svg(SVG, source)
        clean = SVG + figures.CAPTION_FREE
        self.assertEqual(figures.reader_svg(clean, source), clean)


if __name__ == "__main__":
    unittest.main()
