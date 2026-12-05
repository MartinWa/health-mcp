"""The one stylesheet the settings surface serves at `/static/app.css`.

Inline styles are refused by the page's `Content-Security-Policy`, so the tokens and
rules live here and are served as a file. One stylesheet for three small pages beats a
build step: it is cached by the browser and edited in one place.
"""

STYLES = """
@layer base, ui;

@layer base {
  :root {
    color-scheme: light dark;
    --font: system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    --bg: #f3f5f8;
    --surface: #ffffff;
    --field: #ffffff;
    --text: #161b22;
    --muted: #56616f;
    --line: #dde2e9;
    --line-strong: #b3bdc9;
    --accent: #1f6b4a;
    --accent-ink: #ffffff;
    --focus: #0b57d0;
    --alert-ink: #8c1d18;
    --alert-bg: #fdeeec;
    --alert-line: #f0c1bb;
    --ok-ink: #12563a;
    --ok-bg: #e8f5ee;
    --ok-line: #bce2ce;
    --radius: 12px;
    --tap: 3rem;
    --shadow: 0 1px 2px rgb(16 24 40 / 6%), 0 10px 30px rgb(16 24 40 / 5%);
  }

  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0f1318;
      --surface: #171d24;
      --field: #10151b;
      --text: #e6eaf0;
      --muted: #9aa6b4;
      --line: #2a323c;
      --line-strong: #3b4553;
      --accent: #58c294;
      --accent-ink: #08130d;
      --focus: #8ab4ff;
      --alert-ink: #ffc9c2;
      --alert-bg: #331b1a;
      --alert-line: #5a2c29;
      --ok-ink: #b9f0d0;
      --ok-bg: #12291d;
      --ok-line: #255c3d;
      --shadow: none;
    }
  }

  html {
    background: var(--bg);
  }

  body {
    margin: 0;
    color: var(--text);
    font-family: var(--font);
    font-size: 1rem;
    line-height: 1.5;
  }

  h1,
  h2,
  h3,
  legend {
    margin: 0;
    padding: 0;
    line-height: 1.25;
  }

  h1 {
    font-size: 1.5rem;
    letter-spacing: -0.01em;
  }

  h2 {
    font-size: 1.125rem;
  }

  h3 {
    font-size: 1rem;
  }

  p {
    margin: 0;
  }
}

@layer ui {
  .bar {
    position: sticky;
    inset-block-start: 0;
    z-index: 1;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    padding: 0.5rem 1rem;
    background: var(--bg);
    border-block-end: 1px solid var(--line);
  }

  .brand {
    font-weight: 650;
    letter-spacing: -0.01em;
  }

  .nav {
    display: flex;
    gap: 1rem;
    margin-inline-end: auto;
  }

  .nav a {
    color: var(--muted);
    text-decoration: none;
  }

  .nav a:hover {
    color: var(--text);
    text-decoration: underline;
  }

  .table {
    inline-size: 100%;
    border-collapse: collapse;
    font-size: 0.9375rem;
  }

  .table th,
  .table td {
    padding: 0.5rem 0.6rem;
    text-align: start;
    vertical-align: middle;
    border-block-end: 1px solid var(--line);
  }

  .table th {
    color: var(--muted);
    font-weight: 550;
  }

  .table tr:last-child td {
    border-block-end: 0;
  }

  .table form {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem;
    margin: 0;
  }

  .table input {
    min-block-size: 2rem;
    padding: 0.2rem 0.5rem;
  }

  .table button {
    min-block-size: 2rem;
    padding: 0.2rem 0.6rem;
    font-size: 0.875rem;
  }

  .table-wrap {
    overflow-x: auto;
  }

  .secret code {
    display: block;
    overflow-wrap: anywhere;
    padding: 0.6rem 0.8rem;
    background: var(--field);
    border: 1px solid var(--line-strong);
    border-radius: 8px;
  }

  .badge.ok {
    color: var(--ok-ink);
    background: var(--ok-bg);
    border-color: var(--ok-line);
  }

  .badge.off {
    color: var(--alert-ink);
    background: var(--alert-bg);
    border-color: var(--alert-line);
  }

  button.danger {
    color: var(--alert-ink);
    border-color: var(--alert-line);
  }

  .sheet {
    display: grid;
    gap: 1.75rem;
    max-inline-size: 60rem;
    margin-inline: auto;
    padding: 1.5rem 1rem 3rem;
  }

  .login {
    max-inline-size: 27rem;
    margin: 10vh auto 0;
  }

  .card {
    display: grid;
    gap: 0.75rem;
    padding: 1rem 1.25rem;
    background: var(--surface);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    box-shadow: var(--shadow);
  }

  .card-head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 0.75rem;
  }

  .source-card {
    padding: 0.6rem 1rem;
  }

  .source-card .card-head {
    align-items: center;
    flex-wrap: nowrap;
    gap: 0.6rem;
  }

  .source-card .card-head h3 {
    min-inline-size: 0;
    overflow-wrap: anywhere;
  }

  .source-card .card-head h3 a {
    color: inherit;
    text-decoration: underline;
    text-underline-offset: 0.15em;
  }

  .source-card .card-head h3 {
    margin-inline-end: auto;
  }

  .action {
    color: var(--muted);
    font-size: 0.875rem;
    text-decoration: none;
    white-space: nowrap;
  }

  .action:hover,
  .action:focus-visible {
    color: var(--text);
    text-decoration: underline;
  }

  .source-card.expanded {
    gap: 0.55rem;
  }

  .badge {
    padding: 0.1rem 0.55rem;
    color: var(--muted);
    font-size: 0.8125rem;
    border: 1px solid var(--line);
    border-radius: 999px;
    white-space: nowrap;
  }

  .lede {
    max-inline-size: 62ch;
    color: var(--muted);
  }

  .hint {
    color: var(--muted);
    font-size: 0.875rem;
  }

  .stack {
    display: grid;
    gap: 1rem;
  }

  .group {
    display: grid;
    gap: 0.75rem;
  }

  .page-head {
    display: grid;
    gap: 0.35rem;
  }

  .grid {
    display: grid;
    gap: 0.75rem 1rem;
    grid-template-columns: repeat(auto-fit, minmax(14rem, 1fr));
  }

  .source-fields {
    display: grid;
    gap: 0.75rem;
    margin-block-start: 0.75rem;
    padding-block-start: 0.75rem;
    border-block-start: 1px solid var(--line);
  }

  .field-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.75rem;
    margin-block-start: 0.5rem;
  }

  .check.switch {
    display: flex;
    flex: 0 0 auto;
    align-items: center;
    margin: 0;
  }

  .source-form {
    display: grid;
    gap: 0.75rem;
  }

  .source-card .source-form {
    gap: 0.55rem;
  }

  label.check:has(input:disabled) {
    color: var(--muted);
  }

  .field {
    display: grid;
    gap: 0.25rem;
    align-content: start;
  }

  .field > label {
    font-size: 0.9375rem;
    font-weight: 550;
  }

  .field > input,
  .field > select {
    inline-size: 100%;
  }

  input:not([type="checkbox"]),
  select,
  button {
    box-sizing: border-box;
    font: inherit;
  }

  input:not([type="checkbox"]),
  select {
    min-block-size: var(--tap);
    padding: 0.5rem 0.7rem;
    color: inherit;
    background: var(--field);
    border: 1px solid var(--line-strong);
    border-radius: 8px;
  }

  input[readonly] {
    color: var(--muted);
    background: transparent;
    border-style: dashed;
  }

  input:user-invalid {
    border-color: var(--alert-ink);
  }

  input[type="checkbox"] {
    flex: none;
    inline-size: 1.15rem;
    block-size: 1.15rem;
    margin: 0;
    accent-color: var(--accent);
  }

  button {
    min-block-size: var(--tap);
    padding: 0.5rem 1rem;
    color: var(--text);
    background: var(--surface);
    border: 1px solid var(--line-strong);
    border-radius: 8px;
    cursor: pointer;
  }

  button.primary {
    color: var(--accent-ink);
    font-weight: 600;
    background: var(--accent);
    border-color: transparent;
  }

  button.ghost {
    background: transparent;
    border-color: var(--line);
  }

  :where(button, input, select, a):focus-visible {
    outline: 3px solid var(--focus);
    outline-offset: 2px;
  }

  .check {
    display: flex;
    align-items: center;
    gap: 0.55rem;
    min-block-size: var(--tap);
  }

  .check small {
    display: block;
  }

  .categories {
    margin: 0;
    padding: 0;
    border: 0;
  }

  .categories legend {
    font-size: 1rem;
    font-weight: 600;
  }

  .categories .checks {
    display: grid;
    gap: 0 1rem;
    grid-template-columns: repeat(auto-fill, minmax(17rem, 1fr));
  }

  .priority {
    display: grid;
    gap: 0.4rem;
    padding-block: 0.75rem;
    border-block-start: 1px solid var(--line);
  }

  .priority:first-of-type {
    border-block-start: 0;
  }

  .metric-name {
    font-weight: 600;
  }

  .ranks {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
  }

  .ranks label {
    color: var(--muted);
    font-variant-numeric: tabular-nums;
  }

  .ranks select {
    min-inline-size: 9rem;
    inline-size: auto;
  }

  .actions {
    position: sticky;
    inset-block-end: 0;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.75rem 1rem;
    padding-block: 0.75rem;
    background: var(--bg);
    border-block-start: 1px solid var(--line);
  }

  .card .actions {
    position: static;
    padding-block: 0;
    background: none;
  }

  .notice {
    padding: 0.7rem 0.9rem;
    color: var(--alert-ink);
    background: var(--alert-bg);
    border: 1px solid var(--alert-line);
    border-radius: 8px;
  }

  .notice.ok {
    color: var(--ok-ink);
    background: var(--ok-bg);
    border-color: var(--ok-line);
  }

  .foot {
    padding: 1rem;
    color: var(--muted);
    font-size: 0.8125rem;
    text-align: center;
  }

  .visually-hidden {
    position: absolute;
    overflow: hidden;
    inline-size: 1px;
    block-size: 1px;
    margin: -1px;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  @media (width <= 30rem) {
    .sheet {
      padding-inline: 0.75rem;
    }

    .card {
      padding: 0.9rem;
    }

    .bar {
      padding-inline: 0.75rem;
    }
  }
}
"""
