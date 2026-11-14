# Paco — Basic Data Preprocessing and Collation

**Paco** is a web app for collating [PsychoPy](https://www.psychopy.org/) CSV output
files into a single, analysis-ready spreadsheet. Along the way it can exclude
participants who did not complete the experiment, filter out rows from practice
loops and other routines, and remove columns not needed for further analysis.

🔗 **Live app:** https://paco.streamy.psychology.nottingham.ac.uk/

> Need to also preprocess your data and calculate mean RTs and accuracies?
> Try [Francis](https://francis.streamy.psychology.nottingham.ac.uk/).

## Your data stays on your computer

Paco runs entirely inside your web browser. It is a
[Streamlit](https://streamlit.io/) app that runs in the browser through
[stlite](https://github.com/whitphx/stlite) and
[Pyodide](https://pyodide.org/). The ZIP file you select is processed in the
browser tab and is never uploaded to a server.

At startup, the browser loads the app files from the Paco website (or from
your own computer, see below). It also downloads a fixed version of the Python
runtime and packages from jsDelivr and the Python Package Index. Those versions
are pinned in [`app_source/runtime-manifest.json`](app_source/runtime-manifest.json).
Paco has been tested in Brave, Safari and Firefox. On at least some Macs
connected to the University of Nottingham VPN, Firefox cannot reach the Paco
website. If this happens, use Safari or a Chromium-based browser such as Chrome
or Brave, or disconnect from the VPN while you use Paco.

## Features

- **Collate** any number of PsychoPy CSV files from a single ZIP upload (including
  files in subfolders). A `file_name` column is added so rows stay traceable to
  their source file, and all other columns are sorted alphabetically.
- **Step 2 – Filter by minimum rows:** exclude files with fewer than a chosen
  number of rows (e.g. to drop participants who did not finish).
- **Step 3 – Select main loop(s):** keep only the rows belonging to your main
  experiment loop(s), removing practice and other routines.
- **Step 4 – Select columns:** choose exactly which columns to keep in the output.
- Download the result as a single UTF-8 CSV (BOM included, so Excel reads
  non-ASCII characters correctly).

The ZIP file can be up to 200 MB (with up to 50 MB per CSV file).

## Versions

Each release of Paco is tagged with its build ID (for example `2026-11-14.1`),
which is also shown at the bottom of the app. To get the exact version you
used, open the tag on GitHub and download it as a ZIP via
**Code → Download ZIP**.

The earlier version, which ran on a server rather than in the browser, is
available under the tag
[`server-version-final`](https://github.com/jderrfuss/paco/tree/server-version-final).

## Running Paco on your own computer

You can run any version from your own computer instead of the website, for
example to keep using an exact version. You need Python 3 and a browser. An
internet connection is still needed at startup to download the runtime.

1. Download and extract this repository (or a tagged version, see above).
2. Open a terminal in the extracted folder and run:

   ```bash
   python3 -m http.server 8000 --bind 127.0.0.1 --directory app_source
   ```

   On Windows, use `py -3` in place of `python3`.

3. Open http://127.0.0.1:8000/ in your browser. Leave the terminal open while
   you use Paco, and press **Ctrl+C** to stop it.

The page must be served like this. Opening `index.html` directly does not
work, because the browser blocks it from loading the app files. Keep
`--bind 127.0.0.1`: without it, the server is reachable from other computers on
your network. If port 8000 is in use, choose another number.

## How to cite

If you use this app for your research or coursework, please cite it as follows:

> Derrfuss, J. (2026). *Paco: Basic data preprocessing and collation*
> [Computer software]. https://paco.streamy.psychology.nottingham.ac.uk/

## Contact & feedback

Please report issues or suggestions via the
[GitHub issue tracker](https://github.com/jderrfuss/paco/issues), or contact Jan
([jan.derrfuss@nottingham.ac.uk](mailto:jan.derrfuss@nottingham.ac.uk)).

## License

Paco is free software, licensed under the
[GNU Affero General Public License v3.0](LICENSE) (AGPL-3.0). In short: you are
free to use, study, share, and modify it, but if you run a modified version as a
network service, you must make your modified source available to its users.
