"""The public pages: images, links, make commands and email addresses.

A visitor of the repository reads docs/partners.md, docs/players.md,
README.md and its Russian copy README.ru.md. Every image a page shows must
exist, and every file in docs/img must be shown: at most once on the module
pages together and at most once in each README. A README may repeat an
image of a module page, and both READMEs show the same images. Every link
inside the repository must lead to a file, and its #anchor to a heading of
that file. Every make command a page names must be in the Makefile, and the
only email domain is example.com. A page that still waits for a text, a
number or an image of a live run carries the marker TODO(live), and this
check keeps it from being committed half done.
"""

import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
IMAGES = DOCS / "img"
PAGES = [DOCS / "partners.md", DOCS / "players.md"]
READMES = [ROOT / "README.md", ROOT / "README.ru.md"]
PUBLIC = [*PAGES, *READMES]

FENCE = re.compile(r"^\s*(```|~~~)")
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")
CODE_SPAN = re.compile(r"`[^`\n]*`")
IMAGE = re.compile(
    r'!\[[^\]]*\]\(\s*([^)\s]+)(?:\s+"[^"]*")?\s*\)|<img\b[^>]*\bsrc="([^"]+)"'
)
LINK = re.compile(
    r'(?<!!)\[[^\]]*\]\(\s*([^)\s]+)(?:\s+"[^"]*")?\s*\)|<a\b[^>]*\bhref="([^"]+)"'
)
SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)  # https:, mailto: ...
MAKE = re.compile(r"\bmake ([a-z0-9][a-z0-9-]*)")
TARGET = re.compile(r"^([A-Za-z0-9][\w.-]*)\s*:(?!=)", re.MULTILINE)
EMAIL = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)")
TODO_LIVE = re.compile(r"TODO\s*\(live\)", re.IGNORECASE)


def name(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def split_code(text: str) -> tuple[list[str], list[str]]:
    """The lines of a page outside fenced code blocks, and the lines inside."""
    prose: list[str] = []
    code: list[str] = []
    fence = None
    for line in text.splitlines():
        match = FENCE.match(line)
        if match and fence in (None, match.group(1)):
            fence = None if fence else match.group(1)
            continue
        (code if fence else prose).append(line)
    return prose, code


def prose_lines(path: Path) -> Iterator[str]:
    """The text of a page outside code: code blocks and inline code spans dropped."""
    prose, _ = split_code(path.read_text(encoding="utf-8"))
    for line in prose:
        yield CODE_SPAN.sub("", line)


def slug(heading: str) -> str:
    """The anchor GitHub gives a heading: lower case, punctuation dropped,
    spaces turned into hyphens."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)  # a link keeps its text
    text = re.sub(r"[^\w\- ]", "", text.replace("`", "").lower())
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    """The anchors of a page's headings; a repeated one gets -1, -2, ... as on GitHub."""
    seen: Counter[str] = Counter()
    found = set()
    prose, _ = split_code(path.read_text(encoding="utf-8"))
    for line in prose:
        match = HEADING.match(line)
        if match:
            base = slug(match.group(1))
            found.add(f"{base}-{seen[base]}" if seen[base] else base)
            seen[base] += 1
    return found


def images(page: Path) -> list[Path]:
    """The image files a page shows, Markdown or HTML."""
    shown = []
    for line in prose_lines(page):
        for markdown, html in IMAGE.findall(line):
            shown.append((page.parent / (markdown or html)).resolve())
    return shown


def make_targets() -> set[str]:
    return set(TARGET.findall((ROOT / "Makefile").read_text(encoding="utf-8")))


def make_commands(page: Path) -> set[str]:
    """The make targets a page names in code: inline spans and code blocks."""
    prose, code = split_code(page.read_text(encoding="utf-8"))
    spans = [span for line in prose for span in CODE_SPAN.findall(line)]
    return {target for text in spans + code for target in MAKE.findall(text)}


def test_the_slugs_are_those_of_github():
    assert slug("Run it locally") == "run-it-locally"
    assert slug("Scoring and routing") == "scoring-and-routing"
    assert (
        slug('Google Sheet "Clockwork Kingdoms — Players and reports"')
        == "google-sheet-clockwork-kingdoms--players-and-reports"
    )
    assert slug("`make live`: the game, faster") == "make-live-the-game-faster"
    assert slug("Как запустить у себя") == "как-запустить-у-себя"


@pytest.mark.parametrize("page", PUBLIC, ids=name)
def test_every_image_of_a_page_exists(page):
    missing = [str(image) for image in images(page) if not image.is_file()]
    assert not missing, f"{name(page)} shows images that do not exist: {missing}"


def test_every_image_file_is_shown_without_repeats():
    """Every file in docs/img is shown: at most once on the module pages
    together and at most once in each README, which may repeat an image of a
    module page."""
    on_pages = Counter(image for page in PAGES for image in images(page))
    in_readmes = {readme: Counter(images(readme)) for readme in READMES}
    files = sorted(
        path.resolve()
        for path in IMAGES.iterdir()
        if path.is_file() and not path.name.startswith(".")
    )
    wrong = []
    for path in files:
        if on_pages[path] > 1:
            wrong.append(
                f"{path.name}: shown {on_pages[path]} times on the module pages"
            )
        for readme, shown in in_readmes.items():
            if shown[path] > 1:
                wrong.append(
                    f"{path.name}: shown {shown[path]} times in {name(readme)}"
                )
        if not on_pages[path] and not any(s[path] for s in in_readmes.values()):
            wrong.append(f"{path.name}: shown on no page")
    assert not wrong, "; ".join(wrong)


def test_both_readmes_show_the_same_images():
    english, russian = (images(readme) for readme in READMES)
    assert english == russian


@pytest.mark.parametrize("page", PUBLIC, ids=name)
def test_every_link_inside_the_repository_leads_to_a_file_and_a_heading(page):
    broken = []
    for line in prose_lines(page):
        for markdown, html in LINK.findall(line):
            target = markdown or html
            if SCHEME.match(target):
                continue
            path, _, anchor = target.partition("#")
            linked = (page.parent / path).resolve() if path else page
            if not linked.exists():
                broken.append(f"{target}: no such file")
            elif anchor and linked.suffix == ".md" and anchor not in anchors(linked):
                broken.append(f"{target}: no heading with this anchor")
    assert not broken, f"{name(page)}: " + "; ".join(broken)


@pytest.mark.parametrize("page", PUBLIC, ids=name)
def test_every_make_command_is_in_the_makefile(page):
    unknown = sorted(make_commands(page) - make_targets())
    assert not unknown, (
        f"{name(page)} names make commands the Makefile lacks: {unknown}"
    )


@pytest.mark.parametrize("page", PUBLIC, ids=name)
def test_the_only_email_addresses_are_at_example_com(page):
    text = page.read_text(encoding="utf-8")
    other = [
        match.group(0)
        for match in EMAIL.finditer(text)
        if match.group(1).lower() != "example.com"
    ]
    assert not other, f"{name(page)} has email addresses outside example.com: {other}"


def test_no_public_page_waits_for_a_live_run():
    pages = sorted(set(PUBLIC) | set(DOCS.glob("*.md")))
    left = [
        f"{name(page)}:{number}"
        for page in pages
        for number, line in enumerate(
            page.read_text(encoding="utf-8").splitlines(), start=1
        )
        if TODO_LIVE.search(line)
    ]
    assert not left, f"{len(left)} TODO(live) markers left: " + ", ".join(left)
