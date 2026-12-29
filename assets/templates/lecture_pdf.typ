// Static read-only Typst RTL template for Lectra Persian lecture PDFs.
// SECURITY: All untrusted text MUST be loaded strictly from data.json via json().
// Never interpolate user or transcript strings into .typ source code.

#let data = json("data.json")

#set document(
  title: data.at("title", default: "جزوه کلاس"),
  author: "Lectra Bot",
)

#set page(
  paper: "a4",
  margin: (top: 2.0cm, bottom: 2.0cm, left: 1.8cm, right: 1.8cm),
  footer: context [
    #set text(size: 8pt, fill: rgb("#64748b"))
    #grid(
      columns: (1fr, auto),
      align: (right, left),
      [تهیه شده با Lectra],
      [#counter(page).display("1 / 1", both: true)],
    )
  ],
)

#set text(
  font: "Vazirmatn",
  size: 10.5pt,
  lang: "fa",
  region: "IR",
  dir: rtl,
  fill: rgb("#0f172a"),
)

#set par(
  justify: false,
  leading: 0.78em,
  spacing: 0.9em,
)

// Header block
#block(
  width: 100%,
  fill: rgb("#f1f5f9"),
  stroke: (right: 4pt + rgb("#0284c7")),
  inset: 14pt,
  radius: 6pt,
)[
  #text(size: 15pt, weight: "bold", fill: rgb("#0c4a6e"))[#data.at("title", default: "گزارش جلسه")]
  #v(4pt)
  #text(size: 9pt, fill: rgb("#475569"))[
    نوع خروجی: #data.at("kind_label", default: "")
    #if data.at("meta_line", default: "") != "" [ · #data.at("meta_line") ]
  ]
]

#v(10pt)

// Executive summary (if present)
#let summary = data.at("summary", default: "")
#if summary != "" [
  #heading(level: 2)[خلاصه اجرایی]
  #block(
    width: 100%,
    fill: rgb("#f8fafc"),
    stroke: 0.6pt + rgb("#cbd5e1"),
    inset: 10pt,
    radius: 4pt,
  )[#summary]
  #v(6pt)
]

// Structured sections
#for sec in data.at("sections", default: ()) [
  #heading(level: 2)[
    #if sec.at("timestamp", default: "") != "" [
      #text(size: 9pt, fill: rgb("#0369a1"), dir: ltr)[\[#sec.at("timestamp")\]] #h(4pt)
    ]
    #sec.at("heading", default: "")
  ]
  #if sec.at("body", default: "") != "" [
    #sec.at("body")
  ]
  #for b in sec.at("bullets", default: ()) [
    - #b
  ]
  #v(4pt)
]

// Exam highlights (if present)
#let questions = data.at("questions", default: ())
#if questions.len() > 0 [
  #heading(level: 2)[سوالات و نکات امتحانی پرتکرار]
  #for q in questions [
    #block(
      width: 100%,
      stroke: (right: 2.5pt + rgb("#d97706")),
      fill: rgb("#fffbeb"),
      inset: 9pt,
      radius: 4pt,
      below: 8pt,
    )[
      *سوال:* #q.at("question", default: "")
      #if q.at("timestamp", default: "") != "" [
        #h(4pt) #text(size: 8.5pt, fill: rgb("#92400e"), dir: ltr)[\[#q.at("timestamp")\]]
      ]
      #if q.at("answer_hint", default: "") != "" [
        \ *راهنمای پاسخ:* #q.at("answer_hint")
      ]
    ]
  ]
]

// Technical terms glossary (if present)
#let terms = data.at("terms", default: ())
#if terms.len() > 0 [
  #heading(level: 2)[واژه‌نامه اصطلاحات تخصصی]
  #table(
    columns: (1fr, 1fr, 1.4fr),
    stroke: 0.5pt + rgb("#cbd5e1"),
    fill: (_, y) => if y == 0 { rgb("#e2e8f0") } else { none },
    inset: 6pt,
    [*اصطلاح انگلیسی*], [*معادل فارسی*], [*توضیح کوتاه*],
    ..terms.map(t => (
      text(dir: ltr)[#t.at("term", default: "")],
      t.at("fa", default: ""),
      t.at("note", default: ""),
    )).flatten()
  )
]

// Plain paragraphs (for full transcript / Persian translation)
#for p in data.at("paragraphs", default: ()) [
  #if p.at("timestamp", default: "") != "" [
    #text(size: 8.5pt, fill: rgb("#0369a1"), dir: ltr)[\[#p.at("timestamp")\]] #h(4pt)
  ]
  #p.at("text", default: "")
  #v(2pt)
]
