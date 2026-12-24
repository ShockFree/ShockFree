import argparse
import ast
import collections.abc
import io
import re
import subprocess
import sys
import tokenize
import typing
from collections import namedtuple
from pathlib import Path

import yaml

DOCSTRINGS_BANNED = False
SUFFIXES = (".py", ".sh", ".yml", ".yaml")
SKIPPED = ("docs/", "agent/runbooks/", "agent/prompts/", "aftershock-prep/build/", "aftershock-prep/results/")
DIRECTIVE_WORD = re.compile(r"#\s*((?i:noqa)|type:|pragma|shellcheck|yamllint|(fmt|isort|pylint|mypy):)(?![\w-])")
RULE_CODES = r"SC\d+(-SC\d+)?"
MYPY_OPTION = (r"(allow|check|disable|disallow|enable|follow|ignore|implicit|no|show|strict|warn)[a-z_-]*"
               r"(\s*=\s*(\"[^\"]*\"|[\w.,-]+))?")
DIRECTIVES = tuple(re.compile(pattern) for pattern in (
    r"#\s*(?i:noqa)(\s*:\s*[A-Z]+\d+([,\s]+[A-Z]+\d+)*)?",
    r"#\s*type:\s*ignore(\[[\w-]+(\s*,\s*[\w-]+)*\])?",
    r"#\s*pragma:\s*(no ?cover|no branch|no mutate)",
    rf"#\s*shellcheck(\s+(disable=(all|{RULE_CODES})(,{RULE_CODES})*|enable=[\w-]+(,[\w-]+)*|source(-path)?=\S+"
    r"|shell=(sh|bash|dash|ksh|busybox)|external-sources=(true|false)))+",
    r"#\s*yamllint\s+(disable-file|(disable|enable|disable-line)(\s+rule:[\w-]+)*)",
    r"#\s*fmt:\s*(off|on|skip)",
    r"#\s*isort:\s*(off|on|skip|skip_file|split|dont-add-imports)",
    r"#\s*pylint:\s*(skip-file|(disable|disable-next|enable)=[\w-]+(\s*,\s*[\w-]+)*)",
    rf"#\s*mypy:\s*{MYPY_OPTION}(\s*,\s*{MYPY_OPTION})*"))
TYPE_COMMENT = re.compile(r"#\s*type:\s*(.+)")
BUILTIN_TYPES = {"bool", "bytearray", "bytes", "complex", "dict", "float", "frozenset", "int", "list", "object", "set",
                 "str", "tuple", "type"}
KNOWN_TYPES = BUILTIN_TYPES | {name for name in (*typing.__all__, *collections.abc.__all__) if name[:1].isupper()}
VIM_OPTION = r"([a-z]+=[\w.,-]*|(no)?(et|expandtab|ai|autoindent|si|wrap|nu|number))"
HEADERS = tuple(re.compile(pattern) for pattern in (
    r"#\s*coding[:=]\s*[\w.-]+",
    r"#\s*-\*-(\s*(mode|coding)\s*:\s*[\w.-]+\s*;?)+\s*-\*-",
    rf"#\s*vim:\s*(set?\s+)?{VIM_OPTION}([\s:]+{VIM_OPTION})*:?"))
READS_ITSELF = re.compile(r"\b(sed|awk|grep|head|tail|cat)\b[^\n]*\$\{?(0|BASH_SOURCE)\b(?![^\n]*dirname)")
HEREDOC = re.compile(r"<<(-?)[ \t]*((?:'[^'\n]*'|\"[^\"\n]*\"|\\.|[^\s;&|()<>'\"\\])+)")

Result = namedtuple("Result", "text found warnings")
Comment = namedtuple("Comment", "line start end text problem")


class Unparsed(Exception):
    def __init__(self, line, message):
        super().__init__(message)
        self.line = line


def type_expression(source):
    try:
        tree = ast.parse(source.strip(), mode="eval")
    except SyntaxError:
        return False
    attribute_bases = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and id(node) not in attribute_bases:
            if node.id not in KNOWN_TYPES:
                return False
        elif isinstance(node, ast.Constant) and node.value not in (None, Ellipsis):
            return False
        elif isinstance(node, (ast.Call, ast.Compare, ast.BoolOp, ast.UnaryOp)):
            return False
    return True


def directive(segment):
    if any(pattern.fullmatch(segment) for pattern in DIRECTIVES):
        return True
    match = TYPE_COMMENT.fullmatch(segment)
    return bool(match) and all(type_expression(part) for part in match.group(1).split("->", 1))


def allowed(text, line, column):
    text = text.rstrip()
    if line == 1 and column == 0 and text.startswith("#!"):
        return True
    if line <= 2 and any(pattern.fullmatch(text) for pattern in HEADERS):
        return True
    return all(directive(segment) for segment in re.split(r"\s+(?=#)", text))


def extra_text_problem(text):
    return "directive with extra text" if DIRECTIVE_WORD.match(text) else None


def line_starts(text):
    return [0] + [match.end() for match in re.finditer("\n", text)]


def line_of(starts, offset):
    low, high = 0, len(starts)
    while high - low > 1:
        middle = (low + high) // 2
        if starts[middle] <= offset:
            low = middle
        else:
            high = middle
    return low + 1


def comment_at(text, starts, start, problem=None):
    end = text.find("\n", start)
    end = len(text) if end < 0 else end
    return Comment(line_of(starts, start), start, end, text[start:end], problem or extra_text_problem(text[start:end]))


def column_of(starts, comment):
    return comment.start - starts[comment.line - 1]


def cut(text, spans):
    starts = line_starts(text)
    lines = text.split("\n")
    trailing_newline = text.endswith("\n")
    if trailing_newline:
        lines.pop()
    edits = {}
    for start, end, replacement in spans:
        first, last = line_of(starts, start) - 1, line_of(starts, max(start, end - 1)) - 1
        before = lines[first][:start - starts[first]]
        after = lines[last][end - starts[last]:]
        edits[first] = (before, replacement, after)
        for index in range(first + 1, last + 1):
            edits[index] = None
    output = []
    for index, line in enumerate(lines):
        if index not in edits:
            output.append((line, False))
            continue
        if edits[index] is None:
            output.append((None, True))
            continue
        before, replacement, after = edits[index]
        new = before + replacement + after
        if not replacement:
            new = new.rstrip()
        if new.strip():
            output.append((new, False))
        elif index and continues(lines[index - 1]) and index - 1 not in edits:
            output.append(("", False))
        else:
            output.append((None, True))
    kept = squeeze(output)
    return "\n".join(kept) + ("\n" if trailing_newline and kept else "")


def continues(line):
    return (len(line) - len(line.rstrip("\\"))) % 2 == 1


def squeeze(lines):
    kept = []
    index = 0
    while index < len(lines):
        line, removed = lines[index]
        if not removed and line.strip():
            kept.append(line)
            index += 1
            continue
        end = index
        while end < len(lines) and (lines[end][1] or not lines[end][0].strip()):
            end += 1
        region = lines[index:end]
        blanks = [text for text, gone in region if not gone]
        if any(gone for _, gone in region):
            if not kept or end == len(lines):
                blanks = []
            else:
                limit = 1 if lines[end][0][:1].isspace() else 2
                runs = "".join("x" if gone else "b" for _, gone in region).split("x")
                blanks = blanks[:max(limit, max(map(len, runs)))]
        kept.extend(blanks)
        index = end
    return kept


def python_comments(text):
    starts = line_starts(text)
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError) as error:
        raise Unparsed(1, f"cannot tokenize: {error}")
    found = []
    for token in tokens:
        row, column = token.start
        if token.type == tokenize.COMMENT and not allowed(token.string, row, column):
            start = starts[row - 1] + column
            found.append(Comment(row, start, start + len(token.string), token.string, extra_text_problem(token.string)))
    return found


def docstring_nodes(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                yield node, first


def without_docstrings(tree):
    for node, first in list(docstring_nodes(tree)):
        node.body.remove(first)
        if not node.body and not isinstance(node, ast.Module):
            node.body.append(ast.Pass())
    return tree


def python_docstrings(text):
    starts = line_starts(text)
    lines = text.split("\n")
    found = []

    def offset(row, column):
        return starts[row - 1] + len(lines[row - 1].encode()[:column].decode())

    for node, first in docstring_nodes(ast.parse(text)):
        start, end = offset(first.lineno, first.col_offset), offset(first.end_lineno, first.end_col_offset)
        rest = lines[first.end_lineno - 1].encode()[first.end_col_offset:].decode().strip()
        shares_line = rest and not rest.startswith("#")
        problem = "docstring shares its line with other code" if shares_line else None
        replacement = "pass" if len(node.body) == 1 and not isinstance(node, ast.Module) else ""
        found.append((Comment(first.lineno, start, end, "docstring", problem), replacement))
    return found


def process_python(text, docstrings):
    try:
        tree = ast.parse(text)
    except SyntaxError as error:
        raise Unparsed(error.lineno or 1, f"cannot parse: {error.msg}")
    edits = [(comment, "") for comment in python_comments(text)]
    if docstrings:
        edits += python_docstrings(text)
        tree = without_docstrings(tree)
    found = sorted((comment.line, comment.text) for comment, _ in edits)
    warnings = [(comment.line, comment.problem) for comment, _ in edits if comment.problem]
    new = cut(text, [(c.start, c.end, replacement) for c, replacement in edits if not c.problem])
    try:
        same = ast.dump(ast.parse(new)) == ast.dump(tree)
    except SyntaxError:
        same = False
    if not same:
        raise Unparsed(found[0][0] if found else 1, "stripping would change the syntax tree")
    return Result(new, found, warnings)


def heredoc_language(before, after):
    consumer = re.split(r"\$\(|[|;&()`]", re.sub(r"\d*>&\d+", " ", before))[-1]
    rest = re.sub(r"\d*>&\d+", " ", re.sub(r"(^|\s)#.*", "", after))
    pipeline = re.split(r";|&&|\|\||\)|(?<!\|)&(?!&)", rest.replace("|&", "|"))[0]
    stages = [consumer, *pipeline.split("|")[1:]]
    return next(filter(None, map(interpreter, stages)), None)


def interpreter(command):
    words = re.sub(r"\d*>>?\s*(\"[^\"]*\"|'[^']*'|[^\s<>]+)", " ", command).split()
    for index, word in enumerate(words):
        name = word.strip("\"'").rsplit("/", 1)[-1]
        python = re.fullmatch(r"python[\d.]*(\.exe)?", name)
        if not python and name not in ("bash", "sh"):
            continue
        for argument in words[index + 1:]:
            if argument == "-" or (argument == "-s" and not python):
                break
            if not argument.startswith("-") or argument[:2] in ("-c", "-m"):
                return None
        return "python" if python else "shell"
    return None


def embedded(language, source, first, place):
    if "#" not in source:
        return []
    scan = {"python": python_comments, "shell": shell_comments, "yaml": all_yaml_comments}[language]
    try:
        comments = scan(source)
    except Unparsed as error:
        return [Comment(first + error.line - 1, 0, 0, f"cannot scan {language} inside {place}", f"cannot scan {place}")]
    return [Comment(first + c.line - 1, 0, 0, c.text, f"inside {place}; edit by hand") for c in comments]


def shell_comments(text):
    starts = line_starts(text)
    found = []
    stack = [["code", None, 0, False]]
    pending = []
    previous = "\n"
    index = 0

    def push(kind, closer=None):
        stack.append([kind, closer, 0, False])

    def fail(message):
        raise Unparsed(line_of(starts, min(index, len(text) - 1)), message)

    while index < len(text):
        frame = stack[-1]
        kind, closer, cases, test = frame
        char = text[index]
        pair = text[index:index + 2]
        at_word = previous in " \t\n;&|()<>"
        if kind == "single":
            if char == "'":
                stack.pop()
            index += 1
            previous = char
            continue
        if char == "\\":
            if pair != "\\\n":
                previous = "x"
            index += 2
            continue
        if kind == "ansi":
            if char == "'":
                stack.pop()
                previous = char
            index += 1
            continue
        if text.startswith("$((", index):
            push("math", "))")
            index += 3
            previous = "("
            continue
        if pair == "$(":
            push("code", ")")
            index += 2
            previous = "("
            continue
        if pair == "${":
            push("param", "}")
            index += 2
            previous = "{"
            continue
        if char == "`":
            if closer == "`":
                stack.pop()
            else:
                push("code", "`")
            index += 1
            previous = char
            continue
        if kind == "double":
            if char == '"':
                stack.pop()
            index += 1
            previous = char
            continue
        if pair == "$'":
            push("ansi")
            index += 2
            continue
        if pair == "$$" or pair == "$#":
            index += 2
            previous = "x"
            continue
        if char == "'" and not (kind == "param" and len(stack) > 1 and stack[-2][0] == "double"):
            push("single")
            index += 1
            continue
        if char == '"':
            push("double")
            index += 1
            previous = char
            continue
        if kind == "param":
            if char == "}":
                stack.pop()
            index += 1
            previous = char
            continue
        if kind == "math":
            if char == "(":
                frame[2] += 1
            elif char == ")" and cases:
                frame[2] -= 1
            elif pair == "))":
                stack.pop()
                index += 1
            index += 1
            previous = ")"
            continue
        if char == "#" and at_word:
            problem = None
            if test:
                problem = "'#' inside [[ ]]"
            elif closer == "`":
                problem = "'#' inside backticks"
            elif previous not in " \t\n":
                problem = f"'#' right after '{previous}'"
            comment = comment_at(text, starts, index, problem)
            if closer == "`" and "`" in comment.text:
                comment = comment._replace(end=index + comment.text.index("`"))
                comment = comment._replace(text=text[index:comment.end])
            if not allowed(comment.text, comment.line, column_of(starts, comment)):
                found.append(comment)
            index = comment.end
            previous = "x"
            continue
        if char == "\n" and pending:
            index += 1
            for strip_tabs, word, quoted, language in pending:
                first, script = line_of(starts, index), []
                while True:
                    if index >= len(text):
                        fail(f"heredoc {word} is not closed")
                    end = text.find("\n", index)
                    end = len(text) if end < 0 else end
                    body = text[index:end]
                    index = end + 1
                    body = body.lstrip("\t") if strip_tabs else body
                    if body == word:
                        break
                    script.append(body)
                if language:
                    source = "\n".join(script) + "\n"
                    if language == "python" and not quoted:
                        source = source.replace("$", "_")
                    found += embedded(language, source, first, "a heredoc")
            pending = []
            previous = "\n"
            continue
        if text.startswith("<<<", index):
            index += 3
            previous = "<"
            continue
        if pair == "<<":
            match = HEREDOC.match(text, index)
            if not match:
                fail("unreadable heredoc")
            word = re.sub(r"['\"\\]", "", match.group(2))
            before = text[text.rfind("\n", 0, index) + 1:index]
            line_end = text.find("\n", match.end())
            after = text[match.end():len(text) if line_end < 0 else line_end]
            pending.append((match.group(1) == "-", word, word != match.group(2), heredoc_language(before, after)))
            index = match.end()
            previous = "x"
            continue
        if at_word:
            word = re.compile(r"(case|esac|\[\[|\]\])(?=[\s;&|()<>`]|$)").match(text, index)
            if word:
                if word.group(1) == "case":
                    frame[2] += 1
                elif word.group(1) == "esac":
                    frame[2] = max(0, cases - 1)
                else:
                    frame[3] = word.group(1) == "[["
                index = word.end()
                previous = "x"
                continue
        if pair == "((" and at_word:
            push("math", "))")
            index += 2
            previous = "("
            continue
        if char == "(":
            push("code", ")")
            stack[-1][3] = test
        elif char == ")":
            if closer == ")" and not (cases and stack[-1][2]):
                stack.pop()
            elif not cases:
                fail("unbalanced ')'")
        index += 1
        previous = char
    if len(stack) > 1 or pending:
        fail("unterminated quote, substitution or heredoc")
    return found


def process_shell(text):
    found = shell_comments(text)
    listed = [(c.line, c.text) for c in found]
    if found and READS_ITSELF.search(text):
        raise Unparsed(found[0].line, "script reads its own source, so its comments may be output")
    warnings = [(c.line, c.problem) for c in found if c.problem]
    new = cut(text, [(c.start, c.end, "") for c in found if not c.problem])
    return Result(new, listed, warnings)


def yaml_comments(text):
    starts = line_starts(text)
    try:
        tokens = list(yaml.scan(text, Loader=yaml.SafeLoader))
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        raise Unparsed(mark.line + 1 if mark else 1, "cannot scan YAML")
    spans = []
    position = 0
    for token in tokens:
        spans.append((position, token.start_mark.index))
        if isinstance(token, yaml.ScalarToken) and token.style in ("|", ">"):
            header = text.find("\n", token.start_mark.index)
            spans.append((token.start_mark.index + 1, len(text) if header < 0 else header))
        position = max(position, token.end_mark.index)
    spans.append((position, len(text)))
    found = []
    for start, end in spans:
        while True:
            start = text.find("#", start, end)
            if start < 0:
                break
            comment = comment_at(text, starts, start)
            if not allowed(comment.text, comment.line, column_of(starts, comment)):
                found.append(comment)
            start = comment.end
    return sorted(found, key=lambda c: c.start)


def block_scalars(node, key=""):
    if isinstance(node, yaml.MappingNode):
        for name, value in node.value:
            yield from block_scalars(value, str(name.value))
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            yield from block_scalars(item, key)
    elif isinstance(node, yaml.ScalarNode) and node.style == "|":
        yield key, node


def holds_yaml_mapping(text):
    try:
        value = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError):
        return False
    return isinstance(value, dict) and all(isinstance(key, str) and " " not in key for key in value)


def block_language(key, text):
    shebang = text.split("\n", 1)[0]
    if shebang.startswith("#!"):
        return "python" if "python" in shebang else "shell"
    if key.endswith((".sh", ".bash")):
        return "shell"
    if key.endswith(".py"):
        return "python"
    if key.endswith((".yaml", ".yml")) or holds_yaml_mapping(text):
        return "yaml"
    return None


def block_comments(text, workflow):
    found = []
    for document in yaml.compose_all(text, Loader=yaml.SafeLoader):
        for key, node in block_scalars(document):
            language = None if workflow and key == "run" else block_language(key, node.value)
            if language:
                found += embedded(language, node.value, node.start_mark.line + 2, "a block scalar")
    return found


def all_yaml_comments(text, workflow=False):
    found = yaml_comments(text)
    try:
        found += block_comments(text, workflow)
    except yaml.YAMLError:
        raise Unparsed(1, "cannot parse YAML")
    return sorted(found, key=lambda c: c.line)


def run_blocks(node, shell=None):
    if isinstance(node, yaml.MappingNode):
        pairs = {key.value: value for key, value in node.value if isinstance(key, yaml.ScalarNode)}
        own = pairs.get("shell")
        defaults = pairs.get("defaults")
        if defaults is not None:
            for key, value in getattr(defaults, "value", []):
                if key.value == "run":
                    own = next((v for k, v in value.value if k.value == "shell"), own)
        shell = own.value if isinstance(own, yaml.ScalarNode) else shell
        run = pairs.get("run")
        if isinstance(run, yaml.ScalarNode) and run.style:
            yield run, shell
        for _, value in node.value:
            yield from run_blocks(value, shell)
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            yield from run_blocks(item, shell)


def strip_run_blocks(text):
    edits, listed, warnings = [], [], []
    for document in yaml.compose_all(text, Loader=yaml.SafeLoader):
        for node, shell in run_blocks(document):
            if node.style in ("'", '"'):
                quoted = embedded("shell", node.value, node.start_mark.line + 1, "a quoted run string")
                listed += [(node.start_mark.line + 1, c.text) for c in quoted]
                warnings += [(node.start_mark.line + 1, c.problem) for c in quoted]
                continue
            header = text.find("\n", node.start_mark.index) + 1
            block = text[header:node.end_mark.index]
            first = node.start_mark.line + 2
            content = [line for line in block.split("\n") if line.strip()]
            if not content:
                continue
            indent = len(content[0]) - len(content[0].lstrip(" "))
            script = "\n".join(line[indent:] for line in block.split("\n"))
            if not re.search(r"(?m)(^|[\s;&|()<>])#", script):
                continue
            try:
                if shell and shell.split()[0] not in ("bash", "sh"):
                    raise Unparsed(1, f"run block uses shell {shell}")
                if node.style != "|":
                    raise Unparsed(1, "folded run block")
                result = process_shell(script)
            except Unparsed as error:
                line = first + error.line - 1
                listed.append((line, str(error)))
                warnings.append((line, str(error)))
                continue
            listed += [(first + line - 1, comment) for line, comment in result.found]
            warnings += [(first + line - 1, message) for line, message in result.warnings]
            if result.text != script:
                new = "\n".join(" " * indent + line if line else "" for line in result.text.split("\n"))
                new = new.rstrip(" ")
                edits.append((header, node.end_mark.index, new))
    for start, end, new in sorted(edits, reverse=True):
        text = text[:start] + new + text[end:]
    return text, listed, warnings


def normalised(value):
    if isinstance(value, dict):
        return {key: process_shell(item).text if key == "run" and isinstance(item, str) and "\n" in item
                else normalised(item) for key, item in value.items()}
    if isinstance(value, list):
        return [normalised(item) for item in value]
    return value


def process_yaml(name, text):
    workflow = ".github/" in name.replace("\\", "/")
    found = all_yaml_comments(text, workflow)
    new = cut(text, [(c.start, c.end, "") for c in found if not c.problem])
    listed = [(c.line, c.text) for c in found]
    warnings = [(c.line, c.problem) for c in found if c.problem]
    if workflow:
        _, block_listed, _ = strip_run_blocks(text)
        new, _, block_warnings = strip_run_blocks(new)
        listed = sorted(listed + block_listed)
        warnings = sorted(warnings + block_warnings)
    try:
        before = list(yaml.safe_load_all(text))
        after = list(yaml.safe_load_all(new))
        if workflow and before != after:
            before, after = normalised(before), normalised(after)
    except (yaml.YAMLError, Unparsed):
        raise Unparsed(listed[0][0] if listed else 1, "cannot load YAML")
    if before != after:
        raise Unparsed(listed[0][0] if listed else 1, "stripping would change the loaded data")
    return Result(new, listed, warnings)


def process(name, text, docstrings=DOCSTRINGS_BANNED):
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    body = text[len(bom):]
    crlf = "\r\n" in body
    body = body.replace("\r\n", "\n")
    try:
        if name.endswith(".py"):
            result = process_python(body, docstrings)
        elif name.endswith(".sh"):
            result = process_shell(body)
        else:
            result = process_yaml(name, body)
    except Unparsed as error:
        return Result(text, [(error.line, str(error))], [(error.line, str(error))])
    if result.text == body:
        return result._replace(text=text)
    new = result.text.replace("\n", "\r\n") if crlf else result.text
    return result._replace(text=bom + new)


def read(path):
    return Path(path).read_bytes().decode("utf-8")


def tracked_files(root):
    output = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True).stdout
    for name in output.decode("utf-8").split("\0"):
        path = Path(root) / name
        if name.endswith(SUFFIXES) and not name.startswith(SKIPPED) and path.is_file() and not path.is_symlink():
            yield name, path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Find or remove comments in git-tracked .py, .sh and YAML files.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="list comments and exit 1 if there are any")
    mode.add_argument("--write", action="store_true", help="remove comments in place")
    parser.add_argument("--docstrings", action="store_true", default=DOCSTRINGS_BANNED, help="include Python docstrings")
    parser.add_argument("--root", default=Path(__file__).resolve().parents[1], help="repository or worktree to work on")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    total = changed = 0
    for name, path in tracked_files(args.root):
        text = read(path)
        result = process(name, text, docstrings=args.docstrings)
        if args.check:
            for line, comment in result.found:
                print(f"{name}:{line}: {comment}")
            total += len(result.found)
            continue
        for line, message in result.warnings:
            print(f"warning: {name}:{line}: left as is: {message}")
        if result.text != text:
            path.write_bytes(result.text.encode("utf-8"))
            changed += 1
    if args.check:
        print(f"{total} comment(s) found")
        return 1 if total else 0
    print(f"{changed} file(s) changed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
