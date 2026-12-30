// Static read-only Typst RTL template for Lectra Persian Study Guide PDFs.
// SECURITY: All untrusted text MUST be loaded strictly from data.json via json().
// Never interpolate user or transcript strings into .typ source code.
// Fonts bundled: Vazirmatn-Regular.ttf and Vazirmatn-Bold.ttf (use regular/bold only).

#let data = json("data.json")

#let primary = rgb("#1e3a5f")
#let ink = rgb("#0f172a")
#let muted = rgb("#475569")
#let subtle = rgb("#64748b")
#let border = rgb("#cbd5e1")
#let surface = rgb("#f8fafc")
#let surface_alt = rgb("#f1f5f9")
#let amber = rgb("#b45309")
#let amber_bg = rgb("#fffbeb")
#let amber_border = rgb("#fcd34d")

#set document(
  title: data.at("title", default: "جزوه مطالعه"),
  author: "Lectra",
)

#set page(
  paper: "a4",
  margin: (top: 2.0cm, bottom: 2.1cm, left: 1.9cm, right: 1.9cm),
  footer: context [
    #line(length: 100%, stroke: 0.4pt + border)
    #v(4pt)
    #set text(size: 8pt, fill: subtle)
    #grid(
      columns: (1fr, auto),
      align: (right, left),
      [تهیه شده با Lectra · جزوه هوشمند جلسه],
      [صفحه #counter(page).display("1 از 1", both: true)],
    )
  ],
)

#set text(
  font: "Vazirmatn",
  size: 10pt,
  lang: "fa",
  region: "IR",
  dir: rtl,
  fill: ink,
)

#set par(
  justify: false,
  leading: 0.8em,
  spacing: 0.85em,
)

// Keep headings attached to their following content (no orphaned headings)
#show heading: set block(sticky: true)

#show heading.where(level: 2): it => [
  #v(10pt)
  #block(width: 100%, below: 6pt, breakable: false)[
    #text(size: 12pt, weight: "bold", fill: primary)[#it.body]
    #v(2.5pt)
    #line(length: 100%, stroke: 1.1pt + rgb("#cbd5e1"))
  ]
]

#let section_title(label) = heading(level: 2)[#label]

// --- Academic Header / Title Block ---
#block(
  width: 100%,
  fill: surface_alt,
  stroke: (right: 4pt + primary, top: 0.5pt + border, bottom: 0.5pt + border, left: 0.5pt + border),
  inset: (x: 16pt, y: 14pt),
  radius: 6pt,
  breakable: false,
)[
  #grid(
    columns: (1fr, auto),
    align: (right + horizon, left + horizon),
    gutter: 8pt,
    [
      #text(size: 15.5pt, weight: "bold", fill: primary)[#data.at("title", default: "جزوه کلاس")]
    ],
    [
      #box(
        fill: primary,
        inset: (x: 9pt, y: 4pt),
        radius: 10pt,
      )[#text(size: 8pt, weight: "bold", fill: white, dir: ltr)[Lectra Study Guide]]
    ],
  )
  #v(6pt)
  #line(length: 100%, stroke: 0.4pt + rgb("#cbd5e1"))
  #v(5pt)
  #text(size: 8.8pt, fill: muted)[
    #data.at("kind_label", default: "جزوه مطالعه")
    #if data.at("meta_line", default: "") != "" [ · #data.at("meta_line") ]
  ]
]

#v(8pt)

// --- Executive Summary ---
#let summary = data.at("summary", default: "")
#if summary != "" [
  #section_title[خلاصه جامع جلسه]
  #block(
    width: 100%,
    fill: surface,
    stroke: (right: 3pt + primary, top: 0.5pt + border, bottom: 0.5pt + border, left: 0.5pt + border),
    inset: (x: 13pt, y: 11pt),
    radius: 5pt,
    breakable: false,
  )[
    #text(size: 10pt, fill: ink)[#summary]
  ]
  #v(4pt)
]

// --- Structured Topic Sections (Zero Raw Timestamps) ---
#let sections = data.at("sections", default: ())
#if sections.len() > 0 [
  #section_title[سرفصل‌ها و نکات کلیدی]
  #for (idx, sec) in sections.enumerate() [
    #block(width: 100%, below: 8pt)[
      #block(below: 4pt, breakable: false)[
        #box(
          fill: surface_alt,
          stroke: 0.5pt + border,
          inset: (x: 6pt, y: 2pt),
          radius: 4pt,
        )[#text(size: 8.5pt, weight: "bold", fill: primary)[#str(idx + 1)]]
        #h(6pt)
        #text(size: 10.8pt, weight: "bold", fill: primary)[#sec.at("heading", default: "")]
      ]
      #if sec.at("body", default: "") != "" [
        #block(inset: (right: 6pt), below: 4pt)[#sec.at("body")]
      ]
      #let bullets = sec.at("bullets", default: ())
      #if bullets.len() > 0 [
        #block(inset: (right: 8pt))[
          #for b in bullets [
            #text(fill: primary, weight: "bold")[•] #h(4pt) #b \
          ]
        ]
      ]
    ]
  ]
]

// --- Exam Cheat Sheet ---
#let cs = data.at("cheat_sheet", default: (:))
#let cs_defs = cs.at("key_definitions", default: ())
#let cs_formulas = cs.at("formulas", default: ())
#let cs_traps = cs.at("exam_traps", default: ())
#let cs_comps = cs.at("comparisons", default: ())
#let has_cs = cs_defs.len() > 0 or cs_formulas.len() > 0 or cs_traps.len() > 0 or cs_comps.len() > 0

#if has_cs [
  #section_title[تقلب‌نامه و نکات طلایی امتحان]
  #block(
    width: 100%,
    fill: amber_bg,
    stroke: (right: 3pt + amber, top: 0.5pt + amber_border, bottom: 0.5pt + amber_border, left: 0.5pt + amber_border),
    inset: (x: 13pt, y: 11pt),
    radius: 5pt,
  )[
    #if cs_defs.len() > 0 [
      #text(size: 10pt, weight: "bold", fill: amber)[تعاریف کلیدی]
      #v(3pt)
      #for item in cs_defs [
        #text(fill: amber, weight: "bold")[▪] #h(4pt) #item \
      ]
      #v(5pt)
    ]

    #if cs_formulas.len() > 0 [
      #text(size: 10pt, weight: "bold", fill: amber)[فرمول‌ها و قواعد مهم]
      #v(3pt)
      #for f in cs_formulas [
        #block(
          width: 100%,
          fill: white,
          stroke: 0.5pt + amber_border,
          inset: (x: 9pt, y: 5pt),
          radius: 4pt,
          below: 4pt,
          breakable: false,
        )[#text(size: 9.2pt, dir: ltr, fill: ink)[#f]]
      ]
      #v(5pt)
    ]

    #if cs_traps.len() > 0 [
      #text(size: 10pt, weight: "bold", fill: amber)[دام‌های امتحانی]
      #v(3pt)
      #for t in cs_traps [
        #text(fill: amber, weight: "bold")[!] #h(4pt) #t \
      ]
      #v(5pt)
    ]

    #if cs_comps.len() > 0 [
      #text(size: 10pt, weight: "bold", fill: amber)[مقایسه‌های مهم]
      #v(3pt)
      #for comp in cs_comps [
        #block(
          width: 100%,
          fill: white,
          stroke: 0.5pt + amber_border,
          inset: (x: 9pt, y: 7pt),
          radius: 4pt,
          below: 5pt,
          breakable: false,
        )[
          #text(weight: "bold", fill: primary)[#comp.at("topic", default: "")]
          #let pts = comp.at("points", default: ())
          #if pts.len() > 0 [
            #v(2pt)
            #for p in pts [
              #text(fill: subtle)[–] #h(4pt) #p \
            ]
          ]
        ]
      ]
    ]
  ]
  #v(4pt)
]

// --- High-Yield Exam Questions ---
#let questions = data.at("questions", default: ())
#if questions.len() > 0 [
  #section_title[سوالات پرتکرار امتحانی]
  #for (idx, q) in questions.enumerate() [
    #block(
      width: 100%,
      stroke: (right: 2.5pt + amber, top: 0.5pt + border, bottom: 0.5pt + border, left: 0.5pt + border),
      fill: surface,
      inset: (x: 11pt, y: 9pt),
      radius: 4pt,
      below: 7pt,
      breakable: false,
    )[
      #text(weight: "bold", fill: primary)[سوال #str(idx + 1):] #q.at("question", default: "")
      #if q.at("answer_hint", default: "") != "" [
        #v(3pt)
        #text(size: 9.2pt, fill: muted)[
          #text(weight: "bold", fill: amber)[راهنمای پاسخ:] #q.at("answer_hint")
        ]
      ]
    ]
  ]
]

// --- Technical Terms Glossary ---
#let terms = data.at("terms", default: ())
#if terms.len() > 0 [
  #section_title[واژه‌نامه اصطلاحات تخصصی]
  #table(
    columns: (1.05fr, 1fr, 1.55fr),
    stroke: 0.5pt + border,
    fill: (_, y) => if y == 0 { surface_alt } else if calc.odd(y) { surface } else { white },
    inset: (x: 8pt, y: 7pt),
    align: right,
    table.header(
      text(weight: "bold", size: 9.2pt, fill: primary)[اصطلاح انگلیسی],
      text(weight: "bold", size: 9.2pt, fill: primary)[معادل فارسی],
      text(weight: "bold", size: 9.2pt, fill: primary)[توضیح کوتاه],
    ),
    ..terms.map(t => (
      text(dir: ltr, weight: "bold", size: 9pt, fill: primary)[#t.at("term", default: "")],
      text(size: 9.2pt, fill: ink)[#t.at("fa", default: "")],
      text(size: 9pt, fill: muted)[#t.at("note", default: "")],
    )).flatten()
  )
]

// --- Clean Flowing Paragraphs (Translation or Timestamp-Free Fallback) ---
#let paragraphs = data.at("paragraphs", default: ())
#if paragraphs.len() > 0 [
  #if sections.len() > 0 or summary != "" [
    #section_title[متن تکمیلی]
  ]
  #for p in paragraphs [
    #block(width: 100%, below: 7pt)[#p.at("text", default: "")]
  ]
]
