// Synthetic fixture data for Northwind Mail. No real people, addresses or companies.
// Deterministic; loaded before mock.js. All addresses use the reserved .example TLD.
window.MOCK_MAIL = {
  fixture: "northwind-mail-v1",
  synthetic: true,
  user: { name: "Salik Shah", email: "salik@northwind.example", initials: "SS" },
  folder: "Inbox",
  messages: [
    {
      id: "halcyon",
      from: "Halcyon Supply",
      email: "billing@halcyon-supply.example",
      initials: "HS",
      color: "#1f6f5c",
      subject: "Invoice INV-2041 · due Friday",
      preview: "Please find the attached invoice for the Q4 packaging run.",
      time: "9:12 AM",
      unread: true,
      label: "Billing",
      body: [
        "Hi Salik,",
        "Please find the invoice for the Q4 packaging run below. Payment terms are net 14, so the balance is due this Friday.",
        "The warehouse team has already logged the delivery. Let us know if you need a copy of the packing slip."
      ],
      signoff: "Thanks,\nNadia at Halcyon Supply",
      invoice: {
        number: "INV-2041",
        issued: "12 Dec 2026",
        due: "Friday, 18 Dec 2026",
        lines: [
          { item: "Rigid mailer boxes · 2,000 units", amount: "$3,700.00" },
          { item: "Recycled void fill · 40 bags", amount: "$720.00" },
          { item: "Freight and handling", amount: "$400.00" }
        ],
        total: "$4,820.00"
      }
    },
    {
      id: "priya",
      from: "Priya Raman",
      email: "priya@northwind.example",
      initials: "PR",
      color: "#6d4aa8",
      subject: "Design review moved to 3:00 PM",
      preview: "Moved us to the small room by the window so we can spread the boards out.",
      time: "8:40 AM",
      unread: false,
      label: "Design",
      body: [
        "Morning,",
        "I moved the design review to 3:00 PM so we can spread the boards out in the small room by the window.",
        "No prep needed - just bring the two packaging concepts."
      ],
      signoff: "Priya"
    },
    {
      id: "ops",
      from: "Northwind Ops",
      email: "ops@northwind.example",
      initials: "NO",
      color: "#9a5b13",
      subject: "Stock count for December",
      preview: "Count sheets are ready for the warehouse floor. Please confirm by Wednesday.",
      time: "7:55 AM",
      unread: false,
      label: "Ops",
      body: [
        "Team,",
        "The December count sheets are ready for the warehouse floor. Please confirm your counts by Wednesday so we can close the quarter books.",
        "This is a synthetic message in a demo fixture."
      ],
      signoff: "Northwind Ops"
    },
    {
      id: "mira",
      from: "Mira Chen",
      email: "mira@northwind.example",
      initials: "MC",
      color: "#256a86",
      subject: "Coffee next week?",
      preview: "There is a new place on the corner that opens at eight.",
      time: "Yesterday",
      unread: false,
      label: "Personal",
      body: [
        "Hey,",
        "There is a new place on the corner that opens at eight. Coffee next week?"
      ],
      signoff: "Mira"
    }
  ]
};
