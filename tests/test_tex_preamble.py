"""Presentation fixtures; no mathematical correspondence judgments."""

import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer.dashboard import article
from autoformalizer.tex_preamble import presentation
from autoformalizer.reader_context import bibliography


class TeXPreambleTests(unittest.TestCase):
    def test_bibtex_labels_and_nested_titles_remain_plain_text(self):
        result = bibliography('''@article{Sumi21,
author = {Sumi, Ken}, title = {Tropical {Theta} Functions}, year = {2021}, doi = {10.example/id}}
@book{MZ08, author = {Mikhalkin, Grigory and Zharkov, Ilia}, title = "Tropical curves", year = 2008}''')
        self.assertEqual(result['Sumi21']['label'], 'Sumi 2021')
        self.assertEqual(result['Sumi21']['title'], 'Tropical Theta Functions')
        self.assertEqual(result['MZ08']['label'], 'Mikhalkin & Zharkov 2008')

    def test_nested_snippet_ancestors_follow_actual_inclusions(self):
        rows = article([{'id':'root', 'text':r'Before \input{child} After'},
                        {'id':'child', 'text':r'Definition \input{eq_fact} continued.'},
                        {'id':'eq:fact', 'text':'$x=x$'}])
        self.assertEqual([r.get('ancestors', []) for r in rows], [[], ['root'], ['root','child'], ['root'], []])

    def test_setup_is_collapsed_and_macros_preserve_document_meanings(self):
        sources = [
            {"id": "context:preamble", "text": r"""\documentclass{article}
% \newcommand{\fake}{wrong}
\newcommand{\R}{\mathbb{R}}
\newcommand{\norm}[1]{\left\lVert #1\right\rVert}
\DeclareMathOperator{\spanR}{span_{\R}}
\title{Example}\author{}"""},
            {"id": "art:body", "text": r"Use $\norm{x}$ in $\R$."},
        ]
        original = json.dumps(sources)
        result = presentation(sources)
        self.assertEqual(result['setup'][0]['text'], sources[0]['text'])
        self.assertEqual(result['macros']['norm'], {'body': r'\left\lVert #1\right\rVert', 'args': 1})
        self.assertEqual(result['macros']['spanR']['body'], r'\operatorname{span_{\R}}')
        self.assertNotIn('fake', result['macros'])
        self.assertEqual(result['warnings'], [])
        self.assertEqual(article(sources), [{'source_id': 'art:body', 'text': sources[1]['text'], 'first': True, 'warning': None}])
        self.assertEqual(json.dumps(sources), original)
        self.assertEqual(presentation([sources[1]])['macros'], {})

    def test_full_document_keeps_body_and_frozen_inclusions(self):
        sources = [{'id': 'art:doc', 'text': r'''\documentclass{article}
\newcommand{\R}{\mathbb R}
\begin{document}\maketitle Before \input{lem_fact} After\end{document}'''},
                   {'id': 'lem:fact', 'text': r'$x\in\R$.'}]
        rows = article(sources)
        self.assertEqual([r['text'].strip() for r in rows], ['Before', r'$x\in\R$.', 'After'])
        self.assertEqual(presentation(sources)['macros']['R']['body'], r'\mathbb R')

    def test_unsupported_or_malformed_definitions_have_visible_warnings(self):
        source = {'id': 'context:preamble', 'text': r'''\newcommand{\optional}[1][x]{#1}
\newcommand{\good}{ok}
\newcommand{\unclosed}{bad'''}
        result = presentation([source])
        self.assertEqual(list(result['macros']), ['good'])
        self.assertEqual(len(result['warnings']), 2)
