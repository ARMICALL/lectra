// Static read-only Typst RTL template for Lectra Persian Analytical Study Guide PDFs.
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
#let indigo = rgb("#2563eb")
#let indigo_bg = rgb("#eff6ff")
#let indigo_border = rgb("#bfdbfe")
#let amber = rgb("#b45309")
#let amber_bg = rgb("#fffbeb")
#let amber_border = rgb("#fcd34d")
#let emerald = rgb("#047857")
#let emerald_bg = rgb("#ecfdf5")
#let emerald_border = rgb("#a7f3d0")

#set document(
  title: data.at("title", default: "جزوه تحلیلی جلسه"),
  author: "Lectra",
)

#set page(
  paper: "a4",
  margin: (top: 1.9cm, bottom: 2.0cm, left: 1.85cm, right: 1.85cm),
  footer: context [
    #line(length: 100%, stroke: 0.4pt + border)
    #v(4pt)
    #set text(size: 8pt, fill: subtle)
    #grid(
      columns: (1fr, auto),
      align: (right, left),
      [تهیه شده با Lectra · جزوه تحلیلی هوشمند],
      [صفحه #counter(page).display("1 از 1", both: true)],
    )
  ],
)

#set text(
  font: "Vazirmatn",
  size: 9.8pt,
  lang: "fa",
  region: "IR",
  dir: rtl,
  fill: ink,
)

#set par(
  justify: false,
  leading: 0.82em,
  spacing: 0.85em,
)

#show heading: set block(sticky: true)

#show heading.where(level: 2): it => [
  #v(11pt)
  #block(width: 100%, below: 6pt, breakable: false)[
    #text(size: 11.8pt, weight: "bold", fill: primary)[#it.body]
    #v(2.5pt)
    #line(length: 100%, stroke: 1.1pt + border)
  ]
]

#let section_title(label) = heading(level: 2)[#label]

#let render_bullet(b) = [
  #let idx = b.position(":")
  #if idx != none and idx > 0 and idx < 75 [
    #let lbl = b.slice(0, idx)
    #let rest = b.slice(idx + 1).trim()
    #if rest != "" [
      #text(fill: primary, weight: "bold")[•] #h(4pt) #text(weight: "bold", fill: ink)[#lbl:] #rest \
    ] else [
      #text(fill: primary, weight: "bold")[•] #h(4pt) #b \
    ]
  ] else [
    #text(fill: primary, weight: "bold")[•] #h(4pt) #b \
  ]
]

// --- Academic Cover / Header Strip ---
#block(
  width: 100%,
  fill: surface_alt,
  stroke: (right: 4.5pt + primary, top: 0.5pt + border, bottom: 0.5pt + border, left: 0.5pt + border),
  inset: (x: 16pt, y: 14pt),
  radius: 6pt,
  breakable: false,
)[
  #grid(
    columns: (1fr, auto),
    align: (right + horizon, left + horizon),
    gutter: 10pt,
    [
      #text(size: 15.5pt, weight: "bold", fill: primary)[#data.at("title", default: "جزوه تحلیلی جلسه")]
    ],
    [
      #box(
        fill: primary,
        inset: (x: 9pt, y: 4pt),
        radius: 10pt,
      )[#text(size: 7.8pt, weight: "bold", fill: white, dir: ltr)[Lectra Study Guide]]
    ],
  )
  #v(6pt)
  #line(length: 100%, stroke: 0.4pt + border)
  #v(5pt)
  #text(size: 8.6pt, fill: muted)[
    #data.at("kind_label", default: "جزوه تحلیلی و آموزشی")
    #if data.at("meta_line", default: "") != "" [ · #data.at("meta_line") ]
  ]
]

#v(6pt)

// --- Analytical Executive Summary & Learning Objectives ---
#let summary = data.at("summary", default: "")
#let objectives = data.at("learning_objectives", default: ())
#if summary != "" or objectives.len() > 0 [
  #section_title[خلاصه تحلیلی و هدف جلسه]
  #block(
    width: 100%,
    fill: surface,
    stroke: (right: 3pt + primary, top: 0.5pt + border, bottom: 0.5pt + border, left: 0.5pt + border),
    inset: (x: 13pt, y: 11pt),
    radius: 5pt,
    breakable: false,
  )[
    #if summary != "" [
      #text(size: 9.8pt, fill: ink)[#summary]
    ]
    #if objectives.len() > 0 [
      #if summary != "" [
        #v(6pt)
        #line(length: 100%, stroke: 0.4pt + border)
        #v(5pt)
      ]
      #text(size: 9.4pt, weight: "bold", fill: primary)[اهداف یادگیری این جلسه:]
      #v(3pt)
      #for obj in objectives [
        #text(fill: emerald, weight: "bold")[✓] #h(4pt) #obj \
      ]
    ]
  ]
  #v(4pt)
]

// --- Thematic Analytical Sections ---
#let sections = data.at("sections", default: ())
#if sections.len() > 0 [
  #section_title[تحلیل موضوعی سرفصل‌ها]
  #for (idx, sec) in sections.enumerate() [
    #block(width: 100%, below: 11pt)[
      #block(below: 4pt, breakable: false)[
        #box(
          fill: primary,
          inset: (x: 6.5pt, y: 2pt),
          radius: 4pt,
        )[#text(size: 8.2pt, weight: "bold", fill: white)[#str(idx + 1)]]
        #h(6pt)
        #text(size: 11pt, weight: "bold", fill: primary)[#sec.at("heading", default: "")]
      ]
      #let sec_body = sec.at("body", default: "")
      #if sec_body != "" [
        #block(inset: (right: 4pt), below: 5pt)[
          #text(size: 9.8pt, fill: ink)[#sec_body]
        ]
      ]
      #let bullets = sec.at("bullets", default: ())
      #if bullets.len() > 0 [
        #block(inset: (right: 8pt), below: 5pt)[
          #for b in bullets [
            #render_bullet(b)
          ]
        ]
      ]
      #let ex_txt = sec.at("example", default: "")
      #if ex_txt != "" [
        #block(
          width: 100%,
          fill: indigo_bg,
          stroke: (right: 2.5pt + indigo, top: 0.4pt + indigo_border, bottom: 0.4pt + indigo_border, left: 0.4pt + indigo_border),
          inset: (x: 10pt, y: 8pt),
          radius: 4pt,
          below: 5pt,
          breakable: false,
        )[
          #text(size: 9pt, weight: "bold", fill: indigo)[مثال و کاربرد:] #h(3pt) #text(size: 9.3pt, fill: ink)[#ex_txt]
        ]
      ]
      #let code_txt = sec.at("code_or_formula", default: "")
      #if code_txt != "" [
        #block(
          width: 100%,
          fill: surface_alt,
          stroke: 0.6pt + border,
          inset: (x: 10pt, y: 7pt),
          radius: 4pt,
          below: 4pt,
          breakable: false,
        )[
          #text(size: 8.8pt, dir: ltr, fill: primary)[#raw(code_txt, block: true)]
        ]
      ]
    ]
  ]
]

// --- Key Comparisons & Distinctions ---
#let comparisons = data.at("comparisons", default: ())
#if comparisons.len() > 0 [
  #section_title[مقایسه‌ها و تمایزهای کلیدی]
  #for comp in comparisons [
    #block(
      width: 100%,
      fill: white,
      stroke: (right: 2.5pt + primary, top: 0.5pt + border, bottom: 0.5pt + border, left: 0.5pt + border),
      inset: (x: 11pt, y: 8pt),
      radius: 4pt,
      below: 6pt,
      breakable: false,
    )[
      #text(size: 9.8pt, weight: "bold", fill: primary)[#comp.at("topic", default: "")]
      #let items = comp.at("items", default: ())
      #if items.len() > 0 [
        #v(3pt)
        #for it in items [
          #render_bullet(it)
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
  #section_title[تقلب‌نامه و نکات امتحانی]
  #block(
    width: 100%,
    fill: amber_bg,
    stroke: (right: 3pt + amber, top: 0.5pt + amber_border, bottom: 0.5pt + amber_border, left: 0.5pt + amber_border),
    inset: (x: 13pt, y: 11pt),
    radius: 5pt,
  )[
    #if cs_defs.len() > 0 [
      #text(size: 9.8pt, weight: "bold", fill: amber)[تعاریف کلیدی]
      #v(3pt)
      #for item in cs_defs [
        #text(fill: amber, weight: "bold")[▪] #h(4pt) #item \
      ]
      #v(5pt)
    ]

    #if cs_formulas.len() > 0 [
      #text(size: 9.8pt, weight: "bold", fill: amber)[فرمول‌ها و قواعد مهم]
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
        )[#text(size: 9pt, dir: ltr, fill: ink)[#f]]
      ]
      #v(5pt)
    ]

    #if cs_traps.len() > 0 [
      #text(size: 9.8pt, weight: "bold", fill: amber)[دام‌های امتحانی]
      #v(3pt)
      #for t in cs_traps [
        #text(fill: amber, weight: "bold")[!] #h(4pt) #t \
      ]
      #v(5pt)
    ]

    #if cs_comps.len() > 0 [
      #text(size: 9.8pt, weight: "bold", fill: amber)[مقایسه‌های سریع]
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
        #text(size: 9.1pt, fill: muted)[
          #text(weight: "bold", fill: amber)[راهنمای پاسخ:] #q.at("answer_hint")
        ]
      ]
    ]
  ]
]

// --- Closing Key Takeaways ---
#let takeaways = data.at("key_takeaways", default: ())
#if takeaways.len() > 0 [
  #section_title[جمع‌بندی و نکات طلایی]
  #block(
    width: 100%,
    fill: emerald_bg,
    stroke: (right: 3pt + emerald, top: 0.5pt + emerald_border, bottom: 0.5pt + emerald_border, left: 0.5pt + emerald_border),
    inset: (x: 12pt, y: 9pt),
    radius: 5pt,
    breakable: false,
  )[
    #for tk in takeaways [
      #text(fill: emerald, weight: "bold")[★] #h(4pt) #tk \
    ]
  ]
]

// --- Technical Terms Glossary ---
#let terms = data.at("terms", default: ())
#if terms.len() > 0 [
  #section_title[واژه‌نامه و مفاهیم کلیدی]
  #table(
    columns: (1.05fr, 1fr, 1.55fr),
    stroke: 0.5pt + border,
    fill: (_, y) => if y == 0 { surface_alt } else if calc.odd(y) { surface } else { white },
    inset: (x: 8pt, y: 7pt),
    align: right,
    table.header(
      text(weight: "bold", size: 9.1pt, fill: primary)[اصطلاح انگلیسی],
      text(weight: "bold", size: 9.1pt, fill: primary)[معادل فارسی],
      text(weight: "bold", size: 9.1pt, fill: primary)[توضیح کوتاه],
    ),
    ..terms.map(t => (
      text(dir: ltr, weight: "bold", size: 8.9pt, fill: primary)[#t.at("term", default: "")],
      text(size: 9.1pt, fill: ink)[#t.at("fa", default: "")],
      text(size: 8.9pt, fill: muted)[#t.at("note", default: "")],
    )).flatten()
  )
]

// --- Clean Translation Prose ONLY (never raw spoken transcript dumps) ---
#let paragraphs = data.at("paragraphs", default: ())
#if data.at("kind_label", default: "") == "ترجمه فارسی جلسه" and paragraphs.len() > 0 [
  #for p in paragraphs [
    #block(width: 100%, below: 7pt)[#p.at("text", default: "")]
  ]
]
