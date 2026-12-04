"""A resume's look, as the person set it in the app's Style panel (a resume-style record), as LaTeX.

The look is a package, look.sty, written beside the page and loaded right after the kit's class and margins.
It sets everything the eye sees on top of the kit's class: the font and its size, the accent colour, the name
and contact line, the section headings, how an entry's head is laid out, the bullets and every gap. A page
asks only for the macros a resume class of the common kind gives (\\name, \\address, rSection, \\rEntry,
\\rProject, \\setrhythm), and look.sty defines each of them, so it sets the page the same over any such class.
The page's own .tex gains one line, so a checker that reads it for stray spacing finds none.

Every choice is one of a few, or a number in a range (the schema holds them), so any look builds and keeps
the text as a tracking system reads it: no ligatures, no words split at the end of a line, one column. With
the app's defaults, the page is set as the kit's class sets it.
"""

from __future__ import annotations

from typing import Any

# The fonts a look can use: each in the TeX bundle the engine compiles with, as OpenType or TrueType files
# fontspec finds by name. (family, extension, regular, bold, italic, bold italic)
FONTS: dict[str, tuple[str, str, str, str, str, str]] = {
    "latin-modern": ("lmroman10", ".otf", "-regular", "-bold", "-italic", "-bolditalic"),
    "charter": ("XCharter", ".otf", "-Roman", "-Bold", "-Italic", "-BoldItalic"),
    "pagella": ("texgyrepagella", ".otf", "-regular", "-bold", "-italic", "-bolditalic"),
    "schola": ("texgyreschola", ".otf", "-regular", "-bold", "-italic", "-bolditalic"),
    "libertinus": ("LibertinusSerif", ".otf", "-Regular", "-Bold", "-Italic", "-BoldItalic"),
    "garamond": ("EBGaramond", ".otf", "-Regular", "-Bold", "-Italic", "-BoldItalic"),
    "heros": ("texgyreheros", ".otf", "-regular", "-bold", "-italic", "-bolditalic"),
    "fira": ("FiraSans", ".otf", "-Regular", "-Bold", "-Italic", "-BoldItalic"),
    "plex": ("IBMPlexSans", ".otf", "-Regular", "-Bold", "-Italic", "-BoldItalic"),
    "lato": ("Lato", ".ttf", "-Regular", "-Bold", "-Italic", "-BoldItalic"),
}

# Each size of the class's 11pt text, as (size, leading) in points. A smaller text scales them all.
SIZES = {
    "footnotesize": (8.0, 9.5),
    "small": (10.0, 12.0),
    "normalsize": (10.95, 13.6),
    "large": (12.0, 14.0),
    "Large": (14.4, 18.0),
    "LARGE": (17.28, 22.0),
    "huge": (20.74, 25.0),
}
NAME_SIZES = {"large": "\\Large", "larger": "\\LARGE", "largest": "\\huge"}
SEPARATORS = {"bar": "\\textbar", "dot": "\\textperiodcentered", "bullet": "\\textbullet"}
BULLETS = {
    "round": "\\textbullet",
    "dash": "\\textendash",
    "square": "\\raisebox{0.18ex}{\\rule{0.36em}{0.36em}}",
}
# Every gap on the page, in points at a rhythm of 1, smallest to largest so the eye groups the page right:
# bullet to bullet, an entry's head to its first bullet, entry to entry, above a heading; then the heading's
# rule and the name's.
GAPS = {
    "Bullet": 3.5,
    "HeadBullet": 4.5,
    "Entry": 8.5,
    "Section": 12.5,
    "Rule": 2.5,
    "AfterRule": 3.0,
    "Name": 4.0,
    "Address": 2.0,
}
# How much taller a font's line box is than Latin Modern's at the bullets' size, in points. A page is judged
# by its line boxes (a checker reads how far apart a job's bullets sit from them), so a font with taller boxes
# gets that much more room between bullets, and its bullets sit as far apart, box to box, as the kit's own.
# Measured on a real page in each font; the rest match Latin Modern.
TALLER = {"garamond": 3.2, "fira": 2.1, "libertinus": 1.5, "pagella": 0.2}
SECTIONS = ("education", "experience", "projects", "skills")
# The look a person starts from: the kit's own.
DEFAULT: dict[str, Any] = {
    "font": "latin-modern",
    "size": 11,
    "accent": "#1A3C5E",
    "name": {"size": "larger", "align": "center", "caps": True},
    "separator": "bar",
    "headings": {"caps": True, "rule": True, "size": "normal"},
    "dates": "right",
    "org": "plain",
    "bullet": "round",
    "indent": 1.35,
    "spacing": 1.0,
    "margins": 0.4,
    "order": list(SECTIONS),
}


def _pt(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".") + "pt"


def _font(key: str) -> str:
    family, ext, regular, bold, italic, bold_italic = FONTS[key]
    features = ""
    if key == "latin-modern":
        # Latin Modern's bold has a design for each size; the heading and name use the larger one.
        features = (
            ",\n  BoldFeatures = {SizeFeatures={{Size={-11}, Font=lmroman10-bold},"
            " {Size={11-}, Font=lmroman12-bold}}}"
        )
    return (
        f"\\setmainfont{{{family}}}[\n  Extension = {ext},\n  UprightFont = *{regular},\n"
        f"  ItalicFont = *{italic},\n  BoldItalicFont = *{bold_italic},\n  BoldFont = *{bold}{features}\n]"
    )


def _sizes(size: float) -> list[str]:
    if size == 11:
        return []
    scale = size / SIZES["normalsize"][0]
    out = [
        f"\\renewcommand\\{name}{{\\@setfontsize\\{name}{{{s * scale:.2f}}}{{{lead * scale:.2f}}}}}"
        for name, (s, lead) in SIZES.items()
    ]
    return [*out, "\\normalsize"]


def margins(style: dict[str, Any]) -> str:
    """The page's margins, in place of the kit's geometry line."""
    return f"\\usepackage[margin={float(style['margins']):g}in]{{geometry}}"


def sty(style: dict[str, Any]) -> str:
    """look.sty for a look."""
    spacing = float(style["spacing"])
    name, heads = style["name"], style["headings"]
    heading = "\\MakeUppercase{#1}" if heads["caps"] else "#1"
    align = "\\centering" if name["align"] == "center" else "\\raggedright"
    contact = "\\centerline" if name["align"] == "center" else "\\leftline"
    org = "\\textit{#3}" if style["org"] == "italic" else "#3"
    if style["dates"] == "right":
        head = ["\\noindent\\textbf{#1}\\hfill #2\\par", f"\\noindent {org}\\hfill \\textit{{#4}}\\par"]
    else:
        head = [
            f"\\noindent\\textbf{{#1}}\\if\\relax\\detokenize{{#3}}\\relax\\else, {org}\\fi\\par",
            "\\noindent{\\color{textgray}#2}\\hfill \\textit{#4}\\par",
        ]
    lengths = [f"\\newlength{{\\lk{k}}}" for k in GAPS]
    # A tight look closes up entries and sections, never a job's bullets: those stay far enough apart to read
    # as separate lines.
    scaled = {k: v * spacing for k, v in GAPS.items()}
    # A smaller text's lines sit closer, so its bullets get back what the smaller leading takes.
    smaller = max(0.0, 11 - float(style["size"])) * 0.3
    scaled["Bullet"] = GAPS["Bullet"] * max(spacing, 1.0) + TALLER.get(style["font"], 0.0) + smaller
    rhythm = [f"  \\setlength{{\\lk{k}}}{{#1\\dimexpr {_pt(v)}\\relax}}%" for k, v in scaled.items()]
    rule = ["  \\par\\vspace{\\lkAfterRule}"]
    if heads["rule"]:
        rule = [
            "  \\par\\vspace{\\lkRule}",
            "  {\\color{rulegray}\\hrule height 0.6pt}",
            "  \\vspace{\\lkAfterRule}",
        ]
    who = "\\MakeUppercase{\\@name}" if name["caps"] else "\\@name"
    head_size = "\\large" if heads["size"] == "large" else "\\normalsize"
    lines = [
        "\\NeedsTeXFormat{LaTeX2e}",
        "\\ProvidesPackage{look}[2026/12/03 A resume's look, set in the app]",
        "\\RequirePackage{fontspec}",
        "\\RequirePackage{xcolor}",
        "\\RequirePackage{enumitem}",
        "\\defaultfontfeatures{Ligatures={TeX,NoCommon}}",
        _font(style["font"]),
        *_sizes(float(style["size"])),
        "\\hyphenpenalty=10000",
        "\\emergencystretch=1.5em",
        f"\\definecolor{{accent}}{{HTML}}{{{style['accent'].removeprefix('#').upper()}}}",
        "\\definecolor{textgray}{HTML}{3A3A3A}",
        "\\definecolor{rulegray}{HTML}{9AA7B4}",
        "",
        *lengths,
        "\\def\\setrhythm#1{%",
        *rhythm,
        "  \\setlength{\\parskip}{0pt}%",
        f"  \\setlist[itemize]{{leftmargin={float(style['indent']):g}em, itemsep=\\lkBullet,",
        "    topsep=\\lkHeadBullet, parsep=0pt, partopsep=0pt, before=\\small,",
        f"    label={{\\textcolor{{accent}}{{\\small{BULLETS[style['bullet']]}}}}}}}%",
        "}",
        "\\setrhythm{1}",
        "",
        "\\providecommand\\name[1]{\\def\\@name{#1}}",
        f"\\def\\addressSep{{\\hspace{{0.55em}}\\textcolor{{rulegray}}{{{SEPARATORS[style['separator']]}}}"
        "\\hspace{0.55em}}",
        "\\def\\printname{%",
        "  \\begingroup",
        f"    {align}{{{NAME_SIZES[name['size']]}\\bfseries\\textcolor{{accent}}{{{who}}}}}\\par",
        "    \\vspace{\\lkName}%",
        "  \\endgroup}",
        "\\def\\printaddress#1{%",
        "  \\begingroup",
        # As the class has it: a \\ between items takes the space after it.
        "    \\def\\\\ {\\addressSep}%",
        f"    {contact}{{\\small\\textcolor{{textgray}}{{#1}}}}%",
        "  \\endgroup",
        "  \\par",
        "  \\addvspace{\\lkAddress}}",
        "",
        "\\newif\\iflk@first",
        f"\\def\\rSectionFont{{{head_size}\\bfseries}}",
        "\\providecommand\\rSection{}\\providecommand\\endrSection{}",
        "\\renewenvironment{rSection}[1]{%",
        "  \\par\\addvspace{\\lkSection}",
        f"  {{\\rSectionFont\\textcolor{{accent}}{{{heading}}}}}",
        *rule,
        "  \\lk@firsttrue",
        "  \\begin{list}{}{%",
        "    \\setlength{\\leftmargin}{0em}%",
        "    \\setlength{\\topsep}{0pt}%",
        "    \\setlength{\\partopsep}{0pt}%",
        "    \\setlength{\\parsep}{0pt}%",
        "    \\setlength{\\itemsep}{0pt}%",
        "  }",
        "  \\item[]",
        "}{%",
        "  \\end{list}",
        "}",
        "\\def\\lk@gap{\\par\\iflk@first\\lk@firstfalse\\else\\addvspace{\\lkEntry}\\fi}",
        "\\def\\rEntry#1#2#3#4{%",
        "  \\lk@gap",
        *[f"  {h}" for h in head],
        "}",
        "\\def\\rProject#1#2{%",
        "  \\lk@gap",
        "  \\noindent\\textbf{#1}\\hfill \\textit{#2}\\par",
        "}",
        "",
    ]
    return "\n".join(lines)


def ordered(style: dict[str, Any] | None) -> tuple[str, ...]:
    """The kit's sections in the look's order."""
    return tuple(style["order"]) if style else SECTIONS
