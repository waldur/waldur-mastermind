// Cost plan of an infosystem template, rendered by
// infosystem.cost_plan_pdf.create_cost_plan_pdf.
//
// Every value arrives as a string in the `data` JSON input, already
// formatted and translated in Python. Strings are inserted as text, never
// evaluated, so markup characters in names print literally.

#let data = json(bytes(sys.inputs.data))
#let labels = data.labels
#let muted = luma(100)
#let hairline = 0.4pt + luma(200)

#set document(title: data.title)
#set page(
  paper: "a4",
  flipped: true,
  margin: (x: 18mm, top: 18mm, bottom: 22mm),
  footer: context {
    set text(size: 8pt, fill: muted)
    data.title
    h(1fr)
    counter(page).display("1 / 1", both: true)
  },
)
#set text(font: "Source Sans 3", size: 10pt)

#grid(
  columns: (1fr, auto),
  align: (left + bottom, left + bottom),
  text(size: 18pt, weight: "bold", data.title),
  grid(
    columns: 2,
    column-gutter: 10pt,
    row-gutter: 5pt,
    ..data.facts.map(fact => (text(fill: muted, fact.label), fact.value)).flatten(),
  ),
)

#v(8mm)

#grid(
  columns: data.summary.len() * (1fr,),
  column-gutter: 6mm,
  ..data.summary.map(item => block(
    width: 100%,
    inset: 8pt,
    stroke: hairline,
    radius: 3pt,
    {
      text(size: 8pt, weight: "semibold", fill: muted, upper(item.label))
      v(4pt)
      text(size: 13pt, weight: "bold", item.value)
    },
  )),
)

#v(8mm)

#let n = data.phases.len()
#table(
  columns: (auto, 1fr) + n * (auto,),
  align: (left, left) + n * (right,),
  inset: (x: 6pt, y: 5pt),
  stroke: (_, y) => if y == 0 { (bottom: 0.8pt + black) } else { (bottom: hairline) },
  table.header(
    text(weight: "semibold", labels.function),
    text(weight: "semibold", labels.offering),
    ..data.phases.map(phase => text(weight: "semibold", phase + " / " + labels.per_month)),
  ),
  ..for row in data.rows {
    (
      {
        strong(row.name)
        linebreak()
        text(size: 8pt, fill: muted, row.sizing)
      },
      {
        row.offering
        if row.provider != "" {
          linebreak()
          text(size: 8pt, fill: muted, row.provider + " · " + row.plan)
        }
      },
      ..row.phases,
    )
  },
  table.cell(colspan: 2, strong(labels.total)),
  ..data.totals.map(total => strong(total)),
)

#if data.services.len() > 0 {
  v(8mm)
  text(size: 12pt, weight: "bold", labels.services)
  v(2mm)
  table(
    columns: (1fr, auto, auto),
    align: (left, right, right),
    inset: (x: 6pt, y: 5pt),
    stroke: (_, y) => if y == 0 { (bottom: 0.8pt + black) } else { (bottom: hairline) },
    table.header(
      text(weight: "semibold", labels.service),
      text(weight: "semibold", labels.per_month),
      text(weight: "semibold", labels.once),
    ),
    ..for item in data.services {
      (
        {
          strong(item.name)
          linebreak()
          text(size: 8pt, fill: muted, item.plan)
          if item.details != "" {
            text(size: 8pt, fill: muted, " · " + item.details)
          }
        },
        item.monthly,
        item.one_time,
      )
    },
    strong(labels.total),
    strong(data.service_totals.monthly),
    strong(data.service_totals.one_time),
  )
}

#v(6mm)
#text(size: 8pt, fill: muted, labels.note)
