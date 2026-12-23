# Job Tracker

Track job applications on your own computer. Your tracker data stays local;
Job Hunting contacts public career-board feeds when you add a board or refresh it.

## Run

    python -m pip install -r requirements.txt
    python app.py

Or double-click run.bat. Your browser opens at http://127.0.0.1:5001
(SQL Explorer uses 5000, so both can run at the same time).

## Your data

On first run, choose where to save your data. By default, Job Tracker recommends
`~/JobTrackerData`, outside the project folder. The database, contacts, logs,
and PDF attachments stay there on your computer; they are not saved to GitHub.
The selected folder path is remembered in `~/.job-tracker/config.json`.

To back up, copy the selected data folder. To move to another computer, copy
that folder and select it during setup on the other computer. A missing saved
folder is reported at startup, with the recommended location shown.

The app does not import an older `data` folder from inside the project. That
folder is ignored by Git as a safeguard for local data.

## Using it

- The table is the home screen. Change a status right in the table.
- Use the Job Tracking / Job Hunting tabs to switch sections; the search box
  follows the active section. Track company boards hosted by Greenhouse, Lever,
  Ashby or Workday, or add PNC's public Phenom search-results URL, then refresh
  openings on demand. Job Hunting follows openings available on those boards.
  Each listing has a stable Job Hunting ID. **Apply Now** opens the posting,
  creates an Applied record in Job Tracking, and links it to the listing;
  **Link Existing** connects a listing to an existing application. Both
  sections have the same configurable graph.
- Each tracked company has its own optional **Server search**. Leave it blank
  to search all openings; comma- or newline-separated terms are alternatives.
  Workday and PNC (Phenom) use the terms in board searches before paging through
  results. Greenhouse, Lever and Ashby do not expose search in these feeds, so
  their downloaded results are filtered locally. **Edit Criteria** remains a
  separate title/location filter applied after the board results are downloaded.
- **Edit** next to a tracked company reopens the Track a company form with its
  name, careers-board URL and server search filled in. Saving re-checks the
  board; pointing it at a different board closes that company's unapplied
  listings from the old one.
- Job Hunting starts with title terms Analyst, SQL, Database, Power BI, Engineer,
  Supply Chain, Buyer, Planner, or Purchasing, and locations New Jersey or
  Remote. Use **Edit Criteria** to change either list; any title term and any
  location term must match.
  Your criteria are saved in the JobTracker data folder. Other postings are
  discarded from Job Hunting; associated Job Tracking applications are not
  deleted.
- Job Hunting needs a company's hosted careers-board URL; it does not search
  every employer globally. LinkedIn and BioSpace openings are not imported.
  PNC's public Phenom search page is supported. Workday's public feed is
  undocumented and may be rate-limited. To keep Workday refreshes small, pick
  filters such as location or remote type on the company's Workday site, then
  paste that page's URL: the filters in it are applied to every refresh.
  Each company names its filters differently, and the app keeps them as they
  are. When the URL already filters by location (any filter whose name mentions
  location, region or country), Edit Criteria checks only job titles for that
  company, because Workday often lists such jobs as just "2 Locations".
- The chips above the table filter by status; every column also has a funnel filter.
- Click an ID (like #014) to open the pop-up: Job info, Job description,
  Contacts, Log, PDF attachments. Log entries capture their date and status
  and can be edited. Esc closes the pop-up.
- PDF attachments: one resume and one cover letter per application.
  Drop a PDF on a slot, or use Choose file. Uploading again replaces it.
- Follow-up dates show "Today" in yellow and "Overdue" in red, unless the
  application is Accepted, Rejected, Ghosted or Withdrawn.
- Graph works like SQL Explorer's and follows the table's filters and search.
  Saved charts are stored in this browser.

## Settings (top of app.py)

- `STATUSES`: the status list, in order
- `CLOSED_STATUSES`: statuses that don't get follow-up reminders
- `PORT`, `MAX_PDF_MB`

## Files

    app.py                 Python: saves applications, contacts and PDFs
    templates/index.html   Page structure
    static/style.css       Shared look (same as SQL Explorer)
    static/tracker.css     Table, status colours, pop-ups
    static/app.js          Table, filters, search, pop-up, contacts, PDFs
    static/charts.js       Graph section (shared with SQL Explorer)
    static/charts.css      Graph styles and the drag handle
    static/layout.js       Drag handle under the Graph
    static/chart.umd.min.js  Chart.js 4.4.1, kept locally so it works offline
    job_sources.py         Public career-board feed adapters
