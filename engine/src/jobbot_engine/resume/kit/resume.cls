% The class under every built-in resume: a plain article with the name, contact line and entry macros the
% page asks for. look.sty, loaded right after it, sets how all of them look.
\NeedsTeXFormat{LaTeX2e}
\ProvidesClass{resume}[2026/12/18 The built-in resume class]
\LoadClass[11pt,letterpaper]{article}
\RequirePackage[hidelinks]{hyperref}
\pagestyle{empty}
\raggedbottom
\setlength{\parindent}{0pt}
\def\@name{}
\def\@contact{}
\def\name#1{\def\@name{#1}}
\def\address#1{\def\@contact{#1}}
% The contact line wraps when it's longer than the page is wide, rather than run off it.
\def\centerline#1{{\centering#1\par}}
\def\leftline#1{{\raggedright#1\par}}
\newenvironment{rSection}[1]{}{} % look.sty gives it its look
\AtBeginDocument{\thispagestyle{empty}\printname\printaddress{\@contact}}
