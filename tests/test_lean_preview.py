"""Display fixtures, not Lean compilation or live mathematical review."""
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from autoformalizer.lean_preview import declaration_index, declaration_preview, uncomment


class LeanPreviewTests(unittest.TestCase):
    def test_declaration_index_respects_namespaces_and_ignores_comments(self):
        text = '''namespace First
-- def hidden := 1
@[ext] structure Chart where
  size : Nat
def check := "theorem fake : True"
end First
namespace Second
def check := 1
end Second
'''
        self.assertEqual([x['name'] for x in declaration_index(text)],
                         ['First.Chart', 'First.check', 'Second.check'])
        self.assertEqual(declaration_index(text, truncated=True), [])
        self.assertEqual(declaration_index(text + '/- unfinished'), [])

    def test_namespaces_select_exact_name_and_hide_only_proof(self):
        text = '''namespace First
variable {V : Type} [Inhabited V]
theorem same (x : V) : x = x := by
  classical
  rfl
end First
namespace Second
theorem same : True := by trivial
end Second
'''
        result = declaration_preview(text, 'First.same')
        self.assertTrue(result['available'])
        self.assertEqual(result['text'], 'theorem same (x : V) : x = x')
        self.assertEqual(result['namespace'], 'First')
        self.assertEqual(result['context'], ['variable {V : Type} [Inhabited V]'])
        self.assertTrue(result['proof_hidden'])
        self.assertFalse(declaration_preview(text, 'same')['available'])
        self.assertEqual(declaration_preview(text, 'Second.same')['context'], [])

    def test_nested_comments_and_strings_cannot_create_fake_declarations(self):
        text = '''/- theorem target : False := by
/- nested -/
-/
def words := "theorem target : False := by -- not a comment"
-- theorem target : False := by
theorem target (n : Nat) : n = n := by
  /- proof note -/ rfl
theorem unrelated : True := by trivial
'''
        result = declaration_preview(text, 'target')
        self.assertEqual(result['text'], 'theorem target (n : Nat) : n = n')
        words = declaration_preview(text, 'words')
        self.assertIn('"theorem target : False := by -- not a comment"', words['text'])
        self.assertNotIn('unrelated', result['text'])
        self.assertEqual(result['line'], 6)

    def test_definition_keeps_body_and_theorem_keeps_default_binder(self):
        definition = 'def identity (n : Nat) : Nat :=\n  n -- explanatory comment\n\ntheorem check (n : Nat := 1) : n = n := by rfl\n'
        result = declaration_preview(definition, 'identity')
        self.assertEqual(result['text'], 'def identity (n : Nat) : Nat :=\n  n')
        self.assertFalse(result['proof_hidden'])
        self.assertEqual(declaration_preview(definition, 'check')['text'], 'theorem check (n : Nat := 1) : n = n')

    def test_definition_before_local_instance_has_a_compact_preview(self):
        text = "namespace Torus\nnoncomputable section\ndef period : Nat :=\n  1\nlocal instance : Inhabited Nat := inferInstance\nend\nend Torus\n"
        result = declaration_preview(text, 'Torus.period')
        self.assertTrue(result['available'])
        self.assertEqual(result['text'], 'def period : Nat :=\n  1')
        self.assertNotIn('instance', result['text'])

    def test_same_line_attributes_on_structure_and_theorem(self):
        text = '''namespace IntroDG
@[ext] structure CoordinateChart (X : Type) where
  source : Set X
  target : Set X
@[simp] theorem chart_eq (n : Nat) : n = n := by
  rfl
end IntroDG
'''
        chart = declaration_preview(text, 'IntroDG.CoordinateChart')
        self.assertTrue(chart['available'])
        self.assertEqual(chart['text'], 'structure CoordinateChart (X : Type) where\n  source : Set X\n  target : Set X')
        theorem = declaration_preview(text, 'IntroDG.chart_eq')
        self.assertEqual(theorem['text'], 'theorem chart_eq (n : Nat) : n = n')

    def test_uncertain_syntax_and_truncated_modules_require_full_context(self):
        for text, name in [
            ('namespace A\n  namespace B\n  theorem x : True := by trivial\n  end B\nend A', 'A.x'),
            ('theorem x : True := by trivial\ntheorem x : True := by trivial', 'x'),
            ('theorem x : True\n:= by trivial', 'x'),
            ('theorem x : True := by trivial\n/- unfinished', 'x'),
            ('private theorem x : True := by trivial', 'x'),
            ('def «quoted name» := 1', 'quoted name'),
            ('mutual\ndef x := 1\nend', 'x'),
        ]:
            with self.subTest(text=text):
                self.assertFalse(declaration_preview(text, name)['available'])
        self.assertFalse(declaration_preview('def x := 1', 'x', truncated=True)['available'])

    def test_section_variables_leave_scope(self):
        text = 'section\nvariable (n : Nat)\ndef first := n\nend\ndef second := 2\n'
        self.assertEqual(declaration_preview(text, 'first')['context'], ['variable (n : Nat)'])
        self.assertEqual(declaration_preview(text, 'second')['context'], [])

    def test_module_public_section_keeps_names_and_variable_scopes(self):
        text = """module
@[expose] public section
noncomputable section
namespace Example
variable (n : Nat)
theorem same : n = n := rfl
end Example
end
end
public def outside := 1
"""
        self.assertEqual([d["name"] for d in declaration_index(text)], ["Example.same", "outside"])
        preview = declaration_preview(text, "Example.same")
        self.assertEqual(preview["text"], "theorem same : n = n")
        self.assertEqual(preview["context"], ["variable (n : Nat)"])
        self.assertEqual(declaration_preview(text, "outside")["context"], [])

    def test_comment_removal_preserves_offsets_newlines_and_strings(self):
        original = 'def x := "/- string -/" /- outer /- nested -/ note -/\n-- comment\ndef y := 1\n'
        clean, masked, complete = uncomment(original)
        self.assertTrue(complete)
        self.assertEqual(len(clean), len(original))
        self.assertEqual(len(masked), len(original))
        self.assertIn('"/- string -/"', clean)
        self.assertNotIn('outer', clean)
        self.assertEqual(clean.count('\n'), original.count('\n'))
