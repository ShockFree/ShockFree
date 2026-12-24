import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import strip_comments as sc


def lines(*items):
    return "".join(item + "\n" for item in items)


class Base(unittest.TestCase):
    name = "x.py"
    docstrings = False

    def run_on(self, text):
        return sc.process(self.name, text, docstrings=self.docstrings)

    def check(self, before, after, warned=0):
        result = self.run_on(before)
        self.assertEqual(result.text, after)
        self.assertEqual(len(result.warnings), warned, result.warnings)
        again = self.run_on(result.text)
        self.assertEqual(again.text, after, "second pass changed the text")

    def untouched(self, text, warned=0):
        self.check(text, text, warned)


class Python(Base):
    def test_full_line_and_trailing_comments(self):
        self.check(lines("# head", "x = 1   # tail", "    ", "def f():", "    # inner", "    return x"),
                   lines("x = 1", "    ", "def f():", "    return x"))

    def test_hash_in_strings_and_fstrings(self):
        self.untouched(lines('a = "# no"', "b = '''", "# still a string", "'''",
                             'c = f"#{a} {b!r:>{3}} # {\'#\'}"', 'd = f"""', "# {a}", '"""'))

    def test_allowed_comments_stay(self):
        self.untouched(lines("#!/usr/bin/env python", "# -*- coding: utf-8 -*-", "import os  # noqa: F401",
                             "x = os  # type: ignore", "y = 1  # pragma: no cover"))

    def test_encoding_and_shebang_only_at_the_top(self):
        self.check(lines("x = 1", "y = 2", "#!/bin/sh", "# -*- coding: utf-8 -*-"), lines("x = 1", "y = 2"))

    def test_blank_runs_do_not_grow(self):
        self.check(lines("a = 1", "", "", "# one", "", "", "b = 2"), lines("a = 1", "", "", "b = 2"))
        self.check(lines("def f():", "    a = 1", "", "    # one", "", "    return a"),
                   lines("def f():", "    a = 1", "", "    return a"))
        self.check(lines("# head", "", "a = 1", "", "# tail"), lines("a = 1"))

    def test_existing_blank_runs_are_kept(self):
        self.untouched(lines("a = 1", "", "", "", "", "b = 2"))

    def test_comment_inside_brackets(self):
        self.check(lines("x = [", "    1,  # one", "    # two", "    2]"), lines("x = [", "    1,", "    2]"))

    def test_crlf_is_kept(self):
        self.check("a = 1  # c\r\n# d\r\nb = 2\r\n", "a = 1\r\nb = 2\r\n")

    def test_change_that_would_alter_the_tree_is_refused(self):
        text = lines('a = 1', 'b = f"""{a=  # c', '}"""')
        if sys.version_info >= (3, 12):
            self.untouched(text, warned=1)
            self.assertTrue(self.run_on(text).found)

    def test_docstrings_stay_by_default_here(self):
        self.untouched(lines("def f():", '    """doc"""'))


class Docstrings(Base):
    docstrings = True

    def test_module_class_and_function(self):
        self.check(lines('"""Mô tả module."""', "", "import os", "", "", "class A:", '    """Nhiều', "    dòng",
                         '    """', "    x = os", "", "    def f(self):", "        '''d'''", "        return 1"),
                   lines("import os", "", "", "class A:", "    x = os", "", "    def f(self):", "        return 1"))

    def test_empty_body_gets_pass(self):
        self.check(lines("class E(Exception):", '    """Lỗi."""', "", "", "async def f():", '    """d"""'),
                   lines("class E(Exception):", "    pass", "", "", "async def f():", "    pass"))

    def test_one_liner(self):
        self.check(lines('def f(): """Đặt."""'), lines("def f(): pass"))

    def test_other_strings_stay(self):
        self.untouched(lines("x = 1", '"""not a docstring"""', "def f(a='''d'''):", "    return a"))

    def test_shared_line_with_other_code_is_left(self):
        self.untouched(lines('def f(): """d"""; return 1'), warned=1)

    def test_module_that_is_only_a_docstring(self):
        self.check(lines('"""only"""'), "")


class Shell(Base):
    name = "x.sh"

    def test_comments(self):
        self.check(lines("#!/usr/bin/env bash", "# head", "", "a=1   # tail", "if true; then", "  # in", "  b=2", "fi"),
                   lines("#!/usr/bin/env bash", "", "a=1", "if true; then", "  b=2", "fi"))

    def test_hash_that_is_not_a_comment(self):
        self.untouched(lines('echo "# a" \'# b\' $\'it\\\'s # c\' \\# d e#f', "echo $# ${#x} ${x#y} ${x##*/} ${x:-# z}",
                             'echo "${x#"a b"} $(echo "# in") `echo "#"`"', "echo $((16#ff + 1)) $(( $# ))",
                             "(( n = $# ))"))

    def test_multi_line_quotes(self):
        self.untouched(lines('x="a', '# b', '"', "y='", "# c", "'"))

    def test_heredocs(self):
        self.check(lines("cat <<EOF  # c1", "# body", "EOF", "cat <<-'END' <<\"B\"", "\t# body", "\tEND", "# body 2",
                         "B", "read -r a <<<\"# s\"  # c2", "python3 - <<PY", "x = '# python'", "PY"),
                   lines("cat <<EOF", "# body", "EOF", "cat <<-'END' <<\"B\"", "\t# body", "\tEND", "# body 2",
                         "B", "read -r a <<<\"# s\"", "python3 - <<PY", "x = '# python'", "PY"))

    def test_comment_inside_command_substitution_and_arrays(self):
        self.check(lines("x=$(", "  # c", "  ls", ")", "a=( 1  # one", "  2 )"),
                   lines("x=$(", "  ls", ")", "a=( 1", "  2 )"))

    def test_case_inside_command_substitution(self):
        self.check(lines('x="$(case $1 in', "  a) echo 1 ;;  # c", "  *) echo 2 ;;", 'esac)"  # d'),
                   lines('x="$(case $1 in', "  a) echo 1 ;;", "  *) echo 2 ;;", 'esac)"'))

    def test_comment_after_a_continuation_leaves_a_blank_line(self):
        self.check(lines("echo a \\", "  # c", "echo b"), lines("echo a \\", "", "echo b"))

    def test_allowed_comments_stay(self):
        self.untouched(lines("#!/bin/sh", "# shellcheck source=lib.sh", "source lib.sh  # shellcheck disable=SC1091"))

    def test_ambiguous_lines_are_left_with_a_warning(self):
        for line in ("echo a;# c", "[[ a == b || # ]]", "echo `ls # c`"):
            result = self.run_on(line + "\n")
            self.assertEqual(result.text, line + "\n")
            self.assertEqual(len(result.warnings), 1, line)
            self.assertEqual(len(result.found), 1, line)

    def test_file_that_cannot_be_parsed_is_left(self):
        self.untouched(lines("# c", 'echo "open'), warned=1)

    def test_script_that_reads_its_own_source_is_left(self):
        self.untouched(lines("# usage", "sed -n '1,1p' \"$0\""), warned=1)


class Yaml(Base):
    name = "x.yaml"

    def test_comments(self):
        self.check(lines("# head", "a: 1  # tail", "b:", "  # in", "  - x", "  # last", "c: {d: 2}  # e"),
                   lines("a: 1", "b:", "  - x", "c: {d: 2}"))

    def test_hash_in_scalars(self):
        self.untouched(lines("a: \"# q\"", "b: 'x # y'", "c: a#b", "d: |", "  # block", "  text # more", "e: >-",
                             "  # folded", "f: \"multi", "  # line\""))

    def test_comment_after_block_header_and_after_block(self):
        self.check(lines("a: |  # c", "  x", "# d", "b: 1"), lines("a: |", "  x", "b: 1"))

    def test_allowed_comments_stay(self):
        self.untouched(lines("# yamllint disable", "a: 1  # noqa"))

    def test_run_block_is_stripped_with_shell_rules(self):
        self.name = ".github/workflows/x.yml"
        self.check(lines("steps:", "  - run: |", "      # c", "      echo '# s'  # d", "", "      cat <<E", "      # body",
                         "      E", "  - run: echo 1"),
                   lines("steps:", "  - run: |", "      echo '# s'", "", "      cat <<E", "      # body", "      E",
                         "  - run: echo 1"))

    def test_run_block_of_another_shell_is_left(self):
        self.name = ".github/workflows/x.yml"
        text = lines("steps:", "  - shell: pwsh", "    run: |", "      # c", "      ls")
        self.untouched(text, warned=1)

    def test_invalid_yaml_is_left(self):
        self.untouched(lines("a: [  # c"), warned=1)


class Directives(unittest.TestCase):
    real = ("# noqa", "# noqa: E402", "# NOQA:E501,F401", "# type: ignore", "# type: ignore[attr-defined, misc]",
            "# type: int", "# type: List[Dict[str, int]]", "# type: (int, str) -> None", "# type: ignore  # noqa: F401",
            "# pragma: no cover", "# pragma: no branch", "# shellcheck disable=SC1091,SC2034",
            "# shellcheck source=../lib.sh", "# shellcheck shell=bash disable=all", "# yamllint disable",
            "# yamllint disable-line rule:line-length", "# yamllint enable rule:a rule:b", "# yamllint disable-file",
            "# fmt: off", "# fmt: on", "# fmt: skip", "# isort: skip", "# isort:skip_file", "# isort: split",
            "# pylint: disable=invalid-name,C0103", "# pylint: disable-next=unused-argument", "# pylint: skip-file",
            "# mypy: ignore-errors", '# mypy: disable-error-code="attr-defined,misc"',
            "# mypy: check-untyped-defs, warn-return-any", "# type: np.ndarray", "# type: datetime.datetime",
            "# type: Optional[pathlib.Path]", "# type: Sequence[str]")
    prose = ("# noqa because reasons", "# noqa: E402 import order", "# noqa: this one", "# type: whatever prose",
             "# type: the list of runs", "# type: prose", "# type: ignore this please", "# pragma", "# pragma once more",
             "# pragma: no cover because slow", "# shellcheck", "# shellcheck is wrong here",
             "# shellcheck disable=SC1091 because reasons", "# shellcheck disable=SC1091  # reason",
             "# yamllint is noisy", "# yamllint disable for now", "# noqa  # and why",
             "# fmt: off because of the table", "# fmt: later", "# isort: skip this one", "# pylint: disable=x because",
             "# pylint: is noisy", "# mypy: this is wrong", "# mypy: broken", "# type: Because", "# type: Deprecated",
             "# type: List[Because]")

    def process(self, name, comment):
        first, second = ("a: 1", "b: 1") if name.endswith(".yaml") else ("a=1", "b=1")
        text = lines(first, f"{second}  {comment}")
        return text, sc.process(name, text, docstrings=False)

    def test_real_directives_are_kept(self):
        for name in ("x.py", "x.sh", "x.yaml"):
            for comment in self.real:
                self.assertEqual(self.process(name, comment)[1].found, [], (name, comment))

    def test_prose_behind_a_directive_word_is_reported_and_left(self):
        for name in ("x.py", "x.sh", "x.yaml"):
            for comment in self.prose:
                text, result = self.process(name, comment)
                self.assertEqual((len(result.found), len(result.warnings), result.text), (1, 1, text), (name, comment))

    def test_encoding_and_modeline_headers(self):
        for header in ("# -*- coding: utf-8 -*-", "# -*- mode: python; coding: utf-8 -*-", "# vim: set ft=python sw=4 et:"):
            self.assertEqual(sc.process("x.py", lines(header, "a = 1")).found, [], header)
        for header in ("# -*- coding: utf-8 -*- and a story", "# vim: this explains the module"):
            self.assertEqual(len(sc.process("x.py", lines(header, "a = 1")).found), 1, header)

    def test_plain_coding_lines_are_headers(self):
        for header in ("# coding: utf-8", "# coding=utf-8"):
            self.assertEqual(sc.process("x.py", lines("#!/usr/bin/env python", header, "a = 1")).found, [], header)
        for text in (lines("# coding: utf-8 for the accents"), lines("a = 1", "b = 2", "# coding: utf-8")):
            self.assertEqual(len(sc.process("x.py", text).found), 1, text)


class EmbeddedCode(Base):
    name = "x.sh"

    def left(self, text, *numbers):
        result = self.run_on(text)
        self.assertEqual(result.text, text)
        self.assertEqual([line for line, _ in result.found], list(numbers), result.found)
        self.assertEqual([line for line, _ in result.warnings], list(numbers), result.warnings)

    def test_python_heredoc(self):
        self.left(lines('python3 - "$F" <<PY', "import json  # c", 's = {"a": "#$x", "n": $n}', "# d", "PY"), 2, 4)

    def test_shell_heredoc(self):
        self.left(lines("docker exec -i node bash <<'EOF'", "echo '# s' ${#x}", "  # c", "EOF"), 3)
        self.left(lines("sh -s -- a <<-EOF", "\techo a # c", "\tEOF"), 2)

    def test_heredoc_that_is_data(self):
        for head in ("cat <<EOF", "cat > \"$out\" <<EOF", "python3 script.py <<EOF", "python3 -c 'x' <<EOF",
                     "kubectl apply -f - <<EOF", "bash run.sh <<EOF"):
            self.untouched(lines(head, "# data", "EOF"))

    def test_heredoc_piped_to_an_interpreter(self):
        for head in ("cat <<EOF | bash", "cat <<'EOF' 2>&1 | tee log | sh -s -- a", "cat <<EOF |& python3 -"):
            self.left(lines(head, "# c", "EOF"), 2)

    def test_heredoc_piped_elsewhere_is_data(self):
        for head in ("cat <<EOF | kubectl apply -f -", "cat <<EOF || bash", "cat <<EOF && bash", "cat <<EOF; bash",
                     "cat <<EOF | python3 script.py", "cat <<EOF  # | bash"):
            result = self.run_on(lines(head, "# data", "EOF"))
            self.assertIn("# data", result.text, head)
            self.assertNotIn(2, [line for line, _ in result.found], head)

    def test_python_heredoc_that_cannot_be_read(self):
        self.assertEqual(len(self.run_on(lines("python3 <<PY", 'x = """ #', "PY")).found), 1)

    def test_yaml_block_scalars(self):
        self.name = "x.yaml"
        self.left(lines("patches:", "- |", "  kind: A", "  # c", "  b: 1  # d"), 4, 5)
        self.left(lines("data:", "  run.sh: |", "    echo a  # c"), 3)
        self.left(lines("data:", "  tool.py: |", "    x = 1  # c"), 3)
        self.left(lines("data:", "  hook: |", "    #!/bin/sh", "    # c"), 4)
        self.left(lines("data:", "  values.yaml: |", "    - a  # c"), 3)

    def test_yaml_block_scalars_that_are_data(self):
        self.name = "x.yaml"
        self.untouched(lines("a: |", "  # Title", "  Some prose.", "b: >-", "  x == '#'", "c: |", "  plain # text"))

    def test_quoted_run_string(self):
        self.name = ".github/workflows/x.yml"
        self.left(lines("steps:", '  - run: "echo a # c"'), 2)


class Command(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-q")
        self.write("a.py", "x = 1  # c\n")
        self.write("docs/b.py", "# doc\n")
        self.write("note.md", "# title\n")
        self.git("add", "-A")
        self.write("untracked.py", "# u\n")

    def git(self, *argv):
        subprocess.run(["git", "-C", str(self.root), *argv], check=True, capture_output=True)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())

    def main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sc.main([*argv, "--root", str(self.root)])
        return code, out.getvalue()

    def test_check_then_write_then_check(self):
        code, out = self.main("--check")
        self.assertEqual(code, 1)
        self.assertIn("a.py:1", out)
        self.assertNotIn("untracked", out)
        self.assertEqual(self.main("--write")[0], 0)
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 1\n")
        for name in ("docs/b.py", "note.md", "untracked.py"):
            self.assertIn(b"#", (self.root / name).read_bytes(), name)
        self.assertEqual(self.main("--check")[0], 0)


class Repository(unittest.TestCase):
    def test_tracked_files_have_no_comments(self):
        found = [f"{name}:{line}: {text}"
                 for name, path in sc.tracked_files(ROOT)
                 for line, text in sc.process(name, sc.read(path), docstrings=sc.DOCSTRINGS_BANNED).found]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
