# Paco - Basic Data Preprocessing and Collation
# Copyright (C) 2026 Jan Derrfuss
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU Affero General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option) any
# later version. This program is distributed WITHOUT ANY WARRANTY; without even
# the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/>. Source: https://github.com/jderrfuss/paco

import streamlit as st
import pandas as pd
import numpy as np  # stlite: loop combinations
import zipfile
import io
import os
import re
import gc
import json
import asyncio
import hashlib
import warnings  # stlite: see build_csv
import codecs  # stlite: BOM for the streamed CSV
from collections import Counter

# Paco runs entirely in the visitor's browser through stlite (Streamlit on
# Pyodide), loaded by index.html. It started as a copy of the server version
# (paco_server/app/app.py at commit 9a3b658); "# stlite:" comments mark where
# and why it differs. docs/history/browser_prototype_2026-10.md has the design
# notes and measurements.

# stlite: the browser runtime has pandas 3 (stlite 1.13.0, Pyodide 314). pandas
# 3 reads text into its new `str` dtype (backed by pyarrow in the browser),
# whose missing values, assignment rules, regexes and astype(str) differ from
# pandas 2's `object` columns. Paco reads every cell as text (read_member), so
# keep pandas 2's behaviour, which the released results were made with. The
# option exists on pandas 2.3.3 too, where False is already the default.
pd.set_option('future.infer_string', False)

# ==========================================
# 1. HELPER FUNCTIONS
# ==========================================

# stlite: the SQLite visit counter (track_visit) is removed. In the browser the
# database would live in each visitor's own tab memory, so it could never count
# anything. Page loads can be counted from the web server's access log instead.

# stlite: memory caps. These now protect the visitor's own browser tab rather
# than a shared server. Running out of WebAssembly memory does not raise a clean
# MemoryError: the page just hangs (seen with 1000 participants), so the caps
# must stop well short of the ~4 GB WebAssembly ceiling.
#
# stlite: the collated dataset is never held in memory (see summarise_zip and
# build_csv). Reading the ZIP keeps one file at a time, so MAX_TOTAL_MB no longer
# guards memory: it is a zip-bomb guard that bounds how long reading and
# preparing take (~4 s per 100 MB to read, up to ~8 s per 100 MB to prepare).
# What stays in memory is the ZIP itself and the finished download CSV, so
# MAX_OUTPUT_MB now caps the size of that CSV and is checked while it is
# written. Measured in Pyodide (README.md), the peak is about the ZIP size plus
# 1.5x the CSV (the buffer is copied as it grows), so a 200 MB ZIP and a
# 1000 MB CSV peak at roughly 1.9 GB.
MAX_FILE_MB = 50             # one CSV inside the ZIP
MAX_TOTAL_MB = 2000          # uncompressed CSV data read from the ZIP
MAX_OUTPUT_MB = 1000         # size of the download CSV built by "Prepare CSV"

LOOP_SUFFIX = '.thisN'


def format_size(n_bytes):
    """A file size for messages: KB below 1 MB (at least 1 KB), else MB.

    Showing small files in MB gave "0.0 MB", which looked like an empty file.
    """
    if n_bytes < 1024 * 1024:
        return f"{max(1, round(n_bytes / 1024)):,} KB"
    return f"{n_bytes / (1024 * 1024):,.1f} MB"



def is_data_member(filename):
    return filename.lower().endswith('.csv') and not filename.startswith('__MACOSX')


def read_member(z, filename, usecols=None):
    """Read one CSV from the ZIP as strings (to mimic R's cols(.default="c")).

    stlite: shared by both passes over the ZIP so they apply identical rules.
    Returns (status, df, n_bytes). status is 'ok', 'header_too_big',
    'unreadable', 'too_big', 'bad_csv' (pandas could not parse it) or 'short'
    (empty or a single row); df is None unless status is 'ok'. `usecols`
    (column positions) is for the second pass, which needs only some columns.
    """
    max_bytes = MAX_FILE_MB * 1024 * 1024

    # 1. Fast Metadata Check
    if z.getinfo(filename).file_size > max_bytes:
        return 'header_too_big', None, 0

    # 2. Robust Stream Check. Read the member defensively: an encrypted entry
    # raises RuntimeError and a bad-CRC entry raises BadZipFile mid-read. Handle
    # both per file so a single bad member is skipped rather than crashing the
    # page or aborting the whole upload (the outer handler only covers a ZIP
    # that is broken at the archive level).
    try:
        with z.open(filename) as f:
            raw_bytes = f.read(max_bytes + 1)
    except Exception:
        return 'unreadable', None, 0

    if len(raw_bytes) > max_bytes:
        return 'too_big', None, len(raw_bytes)

    try:
        df = pd.read_csv(io.BytesIO(raw_bytes), dtype=str, usecols=usecols)
    except Exception:
        return 'bad_csv', None, len(raw_bytes)
    # Discard empty files or files with a single row
    if len(df) <= 1:
        return 'short', None, len(raw_bytes)
    return 'ok', df, len(raw_bytes)


def loop_combinations(df, loop_cols):
    """stlite: count rows per combination of loops a row belongs to.

    A row belongs to a loop when that loop's .thisN cell is non-null. Nested
    PsychoPy loops mark one row with several loops, so per-loop counts can't be
    added up for Step 3's "any selected loop" filter. Instead count each
    combination, as a bitmask over `loop_cols`: {bitmask: rows}.
    """
    if not loop_cols:
        return {0: len(df)}
    present = df[list(loop_cols)].notna().to_numpy()
    combos, counts = np.unique(present, axis=0, return_counts=True)
    return {sum(1 << int(j) for j in np.flatnonzero(row)): int(n)
            for row, n in zip(combos, counts)}


async def report_progress(progress, done, total, verb):
    """stlite: update the progress bar before each file, counting finished files.

    Called for every file because each call goes through Streamlit, which is
    where it acts on a pending Cancel click (or any other interaction): the
    run stops right there, so a cancel takes effect within about one file. The
    text moves in steps of 10 files ("Read 0/10/20 ... of N files"), and only
    those steps get the 50 ms pause the browser needs to redraw the bar; the
    other files only yield briefly so the click can be received.
    """
    # A click reaches Streamlit only while Python yields, and needs a couple of
    # event-loop turns to get through. Yield first, so the progress call just
    # below (where Streamlit acts on it) already sees it. Zero-length yields
    # cost next to nothing, unlike a timed pause on every file.
    for _ in range(3):
        await asyncio.sleep(0)
    shown = done - done % 10
    progress.progress(shown / total, text=f"{verb} {shown} of {total} files...")
    if done % 10 == 0:
        await asyncio.sleep(0.05)   # long enough for the browser to redraw the bar


def progress_with_cancel(slot, key, on_cancel):
    """stlite: put a progress bar with a Cancel button beside it into `slot`.

    Returns the bar's placeholder. Clicking Cancel makes Streamlit stop the
    running script at its next report_progress call and run `on_cancel` before
    the next run. Nothing is stored until a run finishes, so a stopped run
    leaves no partial data behind.
    """
    with slot.container():
        bar_col, button_col = st.columns([0.82, 0.18], vertical_alignment="center")
        bar = bar_col.empty()
        button_col.button("Cancel", key=key, on_click=on_cancel)
    return bar


def cancel_upload():
    """stlite: Cancel while reading the ZIP: forget the file as if never chosen."""
    st.session_state.uploader_key += 1      # renders an empty uploader
    st.session_state.pop("last_uploaded", None)
    release_dataset()
    st.session_state._upload_notice = "Reading the ZIP file was cancelled."


def cancel_prepare():
    """stlite: Cancel while preparing the CSV: back to the "Prepare" button.

    The prepare request is recorded before building starts, so it must be
    forgotten here; otherwise the next interaction would quietly start again.
    """
    st.session_state.pop("_csv_ready_for", None)
    st.session_state.pop("_csv", None)
    gc.collect()
    st.session_state._prepare_notice = "Preparing the CSV was cancelled."


async def summarise_zip(zip_source, progress):  # stlite: replaces load_data_paco
    """
    Handles Zip uploads, drops empty/1-row files, and resolves the file_name
    column, with zip-bomb protection.

    stlite: reads one CSV at a time and keeps only a summary of each file (its
    name, columns, row count and loop combinations), never the data. The server
    version concatenates every file into one DataFrame, which takes about 4.5x
    the raw CSV size and capped the browser at ~190 heavy participants. Steps
    2-4 are computed from the summary; build_csv reads the ZIP a second time.
    Returns (summary, total_files, discarded_files) where summary is None if
    nothing usable was found.
    """
    MAX_TOTAL_BYTES = MAX_TOTAL_MB * 1024 * 1024

    total_files = 0
    discarded_files = 0
    files = []                   # one dict per retained CSV, in ZIP order
    all_cols = {}                # every column name, in order of first appearance

    # Streamlit reuses the upload buffer across reruns; rewind defensively so a
    # prior read can never leave us positioned mid-stream.
    try:
        zip_source.seek(0)
    except Exception:
        pass

    try:
        with zipfile.ZipFile(zip_source) as z:
            total_uncompressed_size = 0
            # stlite: Python shares one thread with Streamlit's message loop in
            # the browser, so nothing on the page updates while this loop runs
            # (not even st.spinner). report_progress yields before every file.
            n_csv = sum(1 for n in z.namelist() if is_data_member(n))
            for filename in z.namelist():
                if not is_data_member(filename):
                    continue
                await report_progress(progress, total_files, n_csv, "Read")  # stlite
                total_files += 1

                status, df, n_bytes = read_member(z, filename)
                if status == 'header_too_big':
                    st.warning(f"Skipped '{filename}': Header claims it exceeds {MAX_FILE_MB}MB.")
                    discarded_files += 1
                    continue
                if status == 'unreadable':
                    st.warning(f"Skipped '{filename}': could not be read (encrypted or corrupt).")
                    discarded_files += 1
                    continue
                if status == 'too_big':
                    st.warning(f"Skipped '{filename}': Actual size exceeds {MAX_FILE_MB}MB.")
                    discarded_files += 1
                    continue

                total_uncompressed_size += n_bytes
                if total_uncompressed_size > MAX_TOTAL_BYTES:
                    # Refuse outright rather than return a silently truncated dataset.
                    st.error(
                        f"Upload rejected: total uncompressed data exceeds the "
                        f"{MAX_TOTAL_MB}MB limit. Please upload a smaller ZIP."
                    )
                    return None, total_files, discarded_files

                if status != 'ok':          # unparseable, empty or a single row
                    discarded_files += 1
                    continue

                # stlite: keep the summary, drop the data. Column names are
                # shared through all_cols so 1,000 files don't each keep their
                # own copies of the same strings.
                cols = tuple(all_cols.setdefault(c, c) for c in df.columns)
                loop_cols = tuple(c for c in cols if c.endswith(LOOP_SUFFIX))
                files.append({
                    'member': filename,
                    'n_rows': len(df),
                    'columns': cols,
                    # Rows with one field more than the header make pandas use
                    # the first field as the index; build_csv then reads the
                    # whole file rather than selected column positions.
                    'implicit_index': not isinstance(df.index, pd.RangeIndex),
                    'loop_cols': loop_cols,
                    'loop_combos': loop_combinations(df, loop_cols),
                })
                del df
            if n_csv:  # stlite: end on "N of N"
                progress.progress(1.0, text=f"Read {n_csv} of {n_csv} files")
                await asyncio.sleep(0.05)
    except zipfile.BadZipFile:
        st.error("The uploaded file is not a valid ZIP archive.")
        return None, 0, 0

    if not files:
        st.error(
            "No usable CSV files were found in the ZIP "
            "(all were empty, too short, unreadable, or oversized)."
        )
        return None, total_files, discarded_files

    # Pick the name for Paco's bookkeeping column. Normally 'file_name', but if a
    # CSV already has its own 'file_name' column we must not clobber it, so fall
    # back to 'file_name_paco' (then _1, _2, ...). The chosen name is used across
    # the whole dataset and threaded downstream so there is one coherent
    # identifier column; the user's original 'file_name' survives as plain data.
    existing_cols = all_cols
    name_col = 'file_name'
    if name_col in existing_cols:
        base_name, suffix = 'file_name_paco', 0
        name_col = base_name
        while name_col in existing_cols:
            suffix += 1
            name_col = f"{base_name}_{suffix}"

    # Resolve each file's identifier. Use the bare basename when it is unique;
    # for basenames that appear in more than one file (e.g. 's1/data.csv' and
    # 's2/data.csv'), prepend the immediate parent folder so they stay distinct
    # downstream (Step 2 row counts, and telling participants apart in output).
    basenames = [os.path.splitext(os.path.basename(f['member']))[0] for f in files]
    collided = {b for b, n in Counter(basenames).items() if n > 1}
    for f, base in zip(files, basenames):
        if base in collided:
            parent = os.path.basename(os.path.dirname(f['member']))
            f['name'] = f"{parent}/{base}" if parent else base
        else:
            f['name'] = base

    if collided:
        st.warning(
            f"{len(collided)} filename(s) occurred in more than one folder. "
            f"Those files now include their parent folder in '{name_col}' "
            "(e.g. 's1/data') so they remain distinct."
        )
    if name_col != 'file_name':
        st.warning(
            "Your files already contain a 'file_name' column, so Paco added its "
            f"own filename column as '{name_col}' to avoid overwriting your data."
        )

    # stlite: rows per identifier. Two files can still resolve to the same
    # identifier (e.g. 'a/s1/data.csv' and 'b/s1/data.csv' both become
    # 's1/data'); Step 2 counts them together, as the server version does.
    rows_per_name = Counter()
    for f in files:
        rows_per_name[f['name']] += f['n_rows']

    summary = {
        'files': files,
        'name_col': name_col,
        # Same order as the columns of the server version's concatenated frame,
        # which sets the order of the loops offered in Step 3.
        'columns': [name_col] + list(all_cols),
        'n_rows': sum(f['n_rows'] for f in files),
        'rows_per_name': rows_per_name,
        'raw_mb': total_uncompressed_size / (1024 * 1024),
    }
    return summary, total_files, discarded_files


def min_rows_filter(summary, min_rows):
    """stlite: Step 2 from the summary. The count includes the header row.

    Returns (names of the retained files, rows retained, files removed).
    """
    rows_per_name = summary['rows_per_name']
    kept = {name for name, n in rows_per_name.items() if n + 1 >= min_rows}
    return kept, sum(rows_per_name[name] for name in kept), len(rows_per_name) - len(kept)


def loop_lookup(summary):
    """stlite: Step 3's options. Map display name -> real column so we never
    reconstruct (and risk mismatching) a column name from a stripped label."""
    return {c[:-len(LOOP_SUFFIX)]: c for c in summary['columns'] if c.endswith(LOOP_SUFFIX)}


def file_loop_mask(f, selected_cols):
    """stlite: bitmask of the selected loops within one file's loop_combos."""
    return sum(1 << j for j, c in enumerate(f['loop_cols']) if c in selected_cols)


def rows_in_loops(summary, kept_names, selected_cols):
    """stlite: Step 3's row count: rows of the retained files in ANY selected loop."""
    selected_cols = set(selected_cols)
    total = 0
    for f in summary['files']:
        if kept_names is not None and f['name'] not in kept_names:
            continue
        mask = file_loop_mask(f, selected_cols)
        total += sum(n for combo, n in f['loop_combos'].items() if combo & mask)
    return total


async def build_csv(zip_source, summary, kept_names, selected_cols, cols_to_export, progress):
    """Build the download CSV as bytes.

    stlite: streams through the ZIP a second time, one file at a time, applying
    Step 2 (whole files), Step 3 (rows) and Step 4 (columns) to each file and
    appending it to one buffer. The output is byte-identical to the server
    version's single to_csv() of the collated frame: one header, columns in the
    same order (a file without a column gets empty cells), utf-8 with a BOM so
    Excel reads non-ASCII characters correctly. Returns None if the CSV would
    exceed MAX_OUTPUT_MB.
    """
    max_output_bytes = MAX_OUTPUT_MB * 1024 * 1024
    name_col = summary['name_col']
    selected_cols = set(selected_cols)
    needed_cols = set(cols_to_export)
    files = [f for f in summary['files']
             if kept_names is None or f['name'] in kept_names]

    buf = io.BytesIO()
    buf.write(codecs.BOM_UTF8)
    pd.DataFrame(columns=cols_to_export).to_csv(buf, index=False, encoding='utf-8')
    try:
        zip_source.seek(0)
    except Exception:
        pass
    with zipfile.ZipFile(zip_source) as z:
        for i, f in enumerate(files):
            await report_progress(progress, i, len(files), "Prepared")
            if selected_cols:
                mask = file_loop_mask(f, selected_cols)
                if not any(combo & mask for combo in f['loop_combos']):
                    continue        # no rows in the selected loops; skip reading
            # Parse only the columns needed: about 4x faster for a typical
            # Step 4 selection. Values are the same as from a full read.
            usecols = [j for j, c in enumerate(f['columns'])
                       if c in needed_cols or c in selected_cols]
            if f['implicit_index'] or not usecols:
                usecols = None
            status, df, _ = read_member(z, f['member'], usecols)
            if status != 'ok':      # it was readable when the ZIP was first read
                raise RuntimeError(f"'{f['member']}' could not be read a second time.")
            # stlite: pandas 3's read_csv keeps one block per column (pandas 2
            # merged them), so for a file with more than 100 columns insert
            # warns that the frame is "highly fragmented", and the browser
            # console gets that warning once per such file. Adding one column
            # stays cheap and the CSV is the same, so silence just that.
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', pd.errors.PerformanceWarning)
                df.insert(0, name_col, f['name'])
            if selected_cols:
                present = [c for c in f['loop_cols'] if c in selected_cols]
                df = df[df[present].notna().any(axis=1).to_numpy()]
            df.reindex(columns=cols_to_export).to_csv(
                buf, header=False, index=False, na_rep='', encoding='utf-8')
            del df
            if buf.tell() > max_output_bytes:
                return None
    if files:
        progress.progress(1.0, text=f"Prepared {len(files)} of {len(files)} files")
        await asyncio.sleep(0.05)
    return buf.getvalue()


def reset_app():
    """Clears relevant session state to start fresh and forces the uploader to reset."""
    # 1. Increment the uploader key to force Streamlit to render a completely empty uploader
    if 'uploader_key' in st.session_state:
        st.session_state.uploader_key += 1
        
    # 2. Delete the data variables and the Step 2-4 toggles. The toggles are
    #    cleared explicitly so the reset doesn't depend on st.stop() pruning
    #    unrendered widget state.
    keys_to_clear = [
        'summary', 'total_files', 'discarded_files', 'last_uploaded', 'name_col',  # stlite: summary
        'enable_step2', 'enable_step3', 'enable_step4',
        'include_loop_cols', 'include_started_stopped',
        '_csv_ready_for', '_csv',  # stlite: "Prepare CSV" state
    ]
    for key in keys_to_clear:
        if key in st.session_state:
            del st.session_state[key]
    release_dataset()  # stlite

    # 3. Clear all checkbox states from Step 4
    for key in list(st.session_state.keys()):
        if key.startswith("cb_"):
            del st.session_state[key]


def release_dataset():
    """stlite: drop the current dataset summary and its CSV, then collect.

    Called before parsing a new upload and on "Start Over". Otherwise picking a
    new ZIP keeps the previous CSV alive throughout the new parse. Running out
    of WebAssembly memory hangs the tab rather than raising MemoryError, so this
    matters more here than on the server.
    """
    for key in ('summary', 'total_files', 'discarded_files', 'name_col',
                '_csv_ready_for', '_csv'):
        st.session_state.pop(key, None)
    gc.collect()


# ==========================================
# 2. UI & APP SETUP
# ==========================================
st.set_page_config(layout="centered", page_title="Paco")

# Initialize the uploader key if it doesn't exist yet
if 'uploader_key' not in st.session_state:
    st.session_state.uploader_key = 0

st.markdown(
    '<h1 style="color:#FF4B4B;font-size:4.2rem;margin-bottom:0;line-height:1.1;'
    'font-family:\'Source Sans\',sans-serif;font-weight:600;">Paco</h1>',
    unsafe_allow_html=True
)
st.markdown("## Basic Data Preprocessing and Collation")

st.markdown("""
Paco is a web app for collating PsychoPy CSV output files into a single, analysis-ready spreadsheet. Along the way, it can exclude participants who did not complete the experiment, filter out rows from practice loops and other routines, and remove columns not needed for further analysis. 

Need to also preprocess your data and calculate mean RTs and accuracies? Try [Francis](https://francis.streamy.psychology.nottingham.ac.uk/).
""")
st.markdown("---")


def read_build():
    """The build ID that index.html mounts as paco-build.json, or None.

    None when the file is missing (e.g. the app is run outside index.html).
    """
    try:
        with open(os.path.join(os.path.dirname(__file__), "paco-build.json"),
                  encoding="utf-8") as source:
            return json.load(source).get("Paco")
    except (OSError, ValueError, AttributeError):
        return None


def render_footer():
    """How to Cite, Contact & Feedback and Source Code, below the app.

    Called at the end of the page and also just before the st.stop() that
    ends the run while no ZIP is selected, so it shows in every state.
    """
    # Each build links to its own tag on GitHub, which is pushed before the
    # build is published (see release_tools/PUBLISHING.md).
    repository = "https://github.com/jderrfuss/paco"
    build = read_build()
    if build and re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", build):
        source = (f"[The source code of this version (build {build})]({repository}/tree/{build}) "
                  "is on GitHub, together with instructions for running Paco on your own computer.")
    else:
        source = (f"[The source code]({repository}) is on GitHub, together with instructions "
                  "for running Paco on your own computer.")
    st.markdown("---")
    st.markdown("""
#### How to Cite
            
If you use this app for your research or coursework, please cite it as follows: 
Derrfuss, J. (2026). *Paco: Basic data preprocessing and collation* [Computer software]. https://paco.streamy.psychology.nottingham.ac.uk/

#### Contact & Feedback
            
If you encounter any issues or have suggestions for improvement, please contact Jan ([email](mailto:jan.derrfuss@nottingham.ac.uk)).

#### Source Code

Paco is free software (AGPL-3.0).
""")
    st.markdown(source)


# ==========================================
# 3. MAIN PIPELINE
# ==========================================

st.header("Step 1: Upload Zip File")
st.markdown("""
Upload a zip file containing PsychoPy csv files. You can also drag & drop a zip file directly onto the upload field. 
**The maximum ZIP file size is 200 MB (with a max of 50 MB per individual file).**

As long as the zip file is under the limit, it doesn't matter if non-csv files are included—they will simply be ignored.
You can zip your CSV files directly, or zip a folder containing them. Paco will automatically search through any subfolders inside the zip file to find your data.

In the collated file, a new column will be added to the left, representing the file name of the original csv file.
All other columns will be sorted alphabetically.
""")
# stlite: the ZIP limit above must match server.maxUploadSize in index.html.

# stlite: the "anonymised data only" notice and confirmation checkbox are
# replaced, because the file is never sent anywhere: it is read by Python
# running inside this browser tab.
st.info(
    "🔒 **Privacy:** Your files stay on your computer. Paco runs entirely inside "
    "your web browser, so the ZIP file you select is processed locally and is "
    "never uploaded to a server. Closing the tab discards everything."
)

# Notice the dynamic key using the session state variable
uploaded_file = st.file_uploader(
    "Choose a zip file", type=['zip'],
    label_visibility="collapsed",
    key=f"uploader_{st.session_state.uploader_key}"
)

# Stop execution if no file is uploaded yet
if uploaded_file is None:
    _notice = st.session_state.pop("_upload_notice", None)  # stlite: after Cancel
    if _notice:
        st.info(f"{_notice} 👆 Please select your ZIP data to begin.")
    else:
        st.info("👆 Please select your ZIP data to begin.")
    render_footer()
    st.stop()

# Load data into session state only once per upload. Key on a content hash, not
# (name, size): two different files can share a name AND a byte size (e.g. two
# PsychoPy exports differing in only a few cells), which would otherwise both
# defeat this reparse guard and collide in the global build_csv cache below,
# serving one session's data to another. (stlite: there is no global cache
# here, see "Prepare CSV" below, but the reparse guard still needs it.)
#
# Streamlit reruns the whole script on every widget interaction, so hashing the
# (up to 200MB) upload on every rerun would make Steps 2-4 sluggish. file_id is
# a fresh value per uploaded file, so read the bytes and recompute the hash only
# when it changes; otherwise reuse the cached signature.
if st.session_state.get("_upload_file_id") != uploaded_file.file_id:
    file_bytes = uploaded_file.getvalue()
    st.session_state._upload_file_id = uploaded_file.file_id
    st.session_state._upload_sig = (
        uploaded_file.name,
        uploaded_file.size,
        hashlib.sha256(file_bytes).hexdigest(),
    )
else:
    file_bytes = None  # unchanged file; bytes only needed if we actually (re)parse

upload_sig = st.session_state._upload_sig
# Parse only when the signature changes. last_uploaded is recorded on every
# attempt (below), including failures, so a file that produced no usable data is
# not re-parsed on every rerun. Gating on a missing summary instead would do
# exactly that, since a failed parse clears summary but leaves last_uploaded set.
if st.session_state.get("last_uploaded") != upload_sig:
    # A genuinely different file just arrived. Drop the Step 4 checkbox state from
    # the previous upload so column selections can't silently carry over onto
    # same-named columns in the new dataset (without this they only clear on
    # "Start Over"). reset_app() does the same on an explicit reset.
    for _k in [k for k in st.session_state if k.startswith("cb_")]:
        del st.session_state[_k]
    # stlite: free the previous summary and its CSV before parsing this one
    # (this also forgets an earlier "Prepare CSV" click).
    release_dataset()

    if file_bytes is None:
        file_bytes = uploaded_file.getvalue()
    # stlite: progress bar instead of st.spinner (see summarise_zip). stlite
    # runs the page script as a coroutine, so top-level await is allowed.
    _status = st.empty()
    _progress = progress_with_cancel(_status, "cancel_upload", cancel_upload)
    summary, tot_files, disc_files = await summarise_zip(io.BytesIO(file_bytes), _progress)
    _status.empty()

    # Record the upload regardless of outcome so a failed file isn't reparsed
    # on every rerun.
    st.session_state.last_uploaded = upload_sig

    if summary is not None:
        st.session_state.summary = summary
        st.session_state.total_files = tot_files
        st.session_state.discarded_files = disc_files
        st.session_state.name_col = summary['name_col']
    else:
        # New upload produced no usable data: drop any dataset from a prior file
        # so stale results can't linger on screen.
        for _k in ("summary", "total_files", "discarded_files", "name_col"):
            st.session_state.pop(_k, None)

# stlite: Steps 2-4 work on the per-file summary from summarise_zip; there is no
# collated DataFrame. Every count shown is the same as the server version's.
if st.session_state.get("summary") is not None:
    summary = st.session_state.summary
    all_columns = summary['columns']
    # Paco's filename column ('file_name', or a fallback if the data already had
    # a 'file_name' column). Used everywhere the bookkeeping column is referenced.
    name_col = st.session_state.get("name_col", "file_name")
    st.success(
        f"{st.session_state.total_files} CSV files were found. "
        f"{st.session_state.discarded_files} files were discarded (empty, too short, oversized, or unreadable). "
        f"{st.session_state.total_files - st.session_state.discarded_files} files were retained for further analysis."
    )
    st.info(f"The dataset contains **{summary['n_rows']}** rows and **{len(all_columns)}** columns.")

    st.markdown("---")

    # Step 2: Row Filter
    st.header("Step 2: Filter Files by Minimum Number of Rows")
    st.markdown("""
    Exclude files with fewer than the specified number of rows. The count includes the header row, matching the last row number shown in Excel.
    If completed experiments have a specific number of rows, this option can be used to exclude participants who did not finish the experiment.
    """)
    enable_step2 = st.checkbox("Enable filtering by minimum number of rows", key="enable_step2")

    kept_names = None            # stlite: None = every file retained
    min_rows = 0
    if enable_step2:
        min_rows = st.number_input("Minimum number of rows per file:", value=0, min_value=0, step=1)

        kept_names, rows_step2, removed_files = min_rows_filter(summary, min_rows)  # stlite

        st.caption(f"**{rows_step2}** rows retained after filtering. **{removed_files}** files were removed.")

    st.markdown("---")

    # Step 3: Loop Selection
    st.header("Step 3: Select Main Loop(s)")
    st.markdown("""
    Select the loop(s) corresponding to your main experiment.
    This option can be used to select the main trials loop, removing data from all other loops and routines.
    """)
    enable_step3 = st.checkbox("Enable loop selection", key="enable_step3")

    selected_loops = []
    selected_loop_cols = []      # stlite: the .thisN columns behind selected_loops
    if enable_step3:
        loops = loop_lookup(summary)  # stlite

        selected_loops = st.multiselect("Select loop(s) to retain:", list(loops.keys()))

        if selected_loops:
            # Keep row if ANY of the selected loops are not NA (OR logic)
            selected_loop_cols = [loops[loop] for loop in selected_loops]
            rows_step3 = rows_in_loops(summary, kept_names, selected_loop_cols)  # stlite
            st.caption(f"**{rows_step3}** rows retained after loop filtering.")

    st.markdown("---")

    # Step 4: Column Selection
    st.header("Step 4: Select Columns to Retain")
    st.markdown("""
    Choose which columns to retain in the final output.
    This option can be used to remove columns not needed for further analysis.
    Note that PACO retains all columns, even if they appear in only one output file. If you encounter unexpected column names, this might be the reason.
    """)
    enable_step4 = st.checkbox("Enable column selection", key="enable_step4")

    final_cols = []

    if enable_step4:
        include_loop_cols = st.checkbox("Include columns associated with loops (.thisN, .thisTrialN, etc.)?", value=False, key="include_loop_cols")
        include_started_stopped = st.checkbox("Include columns ending in .started or .stopped?", value=False, key="include_started_stopped")

        all_avail_cols = set(all_columns) - {name_col}

        loop_pattern = re.compile(r'\.(thisN|thisTrialN|thisIndex|thisRepN|ran)$')
        started_pattern = re.compile(r'\.(started|stopped)$')

        if not include_loop_cols:
            all_avail_cols = {c for c in all_avail_cols if not loop_pattern.search(c)}
        if not include_started_stopped:
            all_avail_cols = {c for c in all_avail_cols if not started_pattern.search(c)}

        selectable_cols = sorted(list(all_avail_cols))

        # Select All / Unselect All Buttons
        b1, b2 = st.columns([0.15, 0.85])
        if b1.button("Select All"):
            for c in selectable_cols:
                st.session_state[f"cb_{c}"] = True
        if b2.button("Unselect All"):
            for c in selectable_cols:
                st.session_state[f"cb_{c}"] = False

        st.write("**Select columns:**")

        # Determine the halfway point to split columns evenly
        half_point = (len(selectable_cols) + 1) // 2
        col_list1 = selectable_cols[:half_point]
        col_list2 = selectable_cols[half_point:]

        c_left, c_right = st.columns(2)

        # Render left column
        with c_left:
            for c in col_list1:
                if f"cb_{c}" not in st.session_state:
                    st.session_state[f"cb_{c}"] = False
                if st.checkbox(c, key=f"cb_{c}"):
                    final_cols.append(c)

        # Render right column
        with c_right:
            for c in col_list2:
                if f"cb_{c}" not in st.session_state:
                    st.session_state[f"cb_{c}"] = False
                if st.checkbox(c, key=f"cb_{c}"):
                    final_cols.append(c)

    else:
        # If Step 4 is disabled, retain all columns alphabetically (except the
        # bookkeeping filename column, which is always placed first below)
        final_cols = sorted(list(set(all_columns) - {name_col}))

    st.markdown("---")

    # ------------------------------------------
    # Output Preparation
    # ------------------------------------------
    st.header("Download Data")

    cols_to_export = [name_col] + final_cols
    _all_col_set = set(all_columns)
    cols_to_export = [c for c in cols_to_export if c in _all_col_set]

    if enable_step4 and not final_cols:
        st.info("Select at least one column in Step 4 to include in the download.")

    # Cheap signature of everything that determines the output, so the CSV is
    # only rebuilt when the selection actually changes.
    cache_key = (
        st.session_state.get("last_uploaded"),
        enable_step2, min_rows,
        enable_step3, tuple(selected_loops),
        tuple(cols_to_export),
    )
    # stlite: build the CSV only on request. Re-serializing the whole dataset on
    # every rerun made each Step 2-4 click take ~4 s (100 participants) to ~12 s
    # (300 participants) in the browser. Streamlit's own deferred download (a
    # callable passed as `data`) hangs under stlite 1.9.2, so use an explicit
    # "Prepare" step instead. Any change to the selection changes cache_key,
    # which hides the stale download again.
    #
    # One slot holds the Prepare button, then a progress bar, then the download
    # button, all within the run triggered by the click (no st.rerun).
    #
    # stlite: the CSV is kept in session_state rather than st.cache_data, which
    # stores a pickled copy and unpickles another one on every rerun: up to
    # three copies of what is now the largest object in memory.
    ready_slot = st.empty()      # stlite: "CSV is ready" message, above the button
    download_slot = st.empty()
    if st.session_state.get("_csv", (cache_key,))[0] != cache_key:
        st.session_state.pop("_csv")         # stlite: selection changed; free the old CSV
        gc.collect()
    if st.session_state.get("_csv_ready_for") != cache_key:
        if download_slot.button("Prepare CSV for download", type="primary"):
            st.session_state._csv_ready_for = cache_key
    _notice = st.session_state.pop("_prepare_notice", None)  # stlite: after Cancel
    if _notice and st.session_state.get("_csv_ready_for") != cache_key:
        st.caption(_notice)
    if st.session_state.get("_csv_ready_for") == cache_key:
        if "_csv" not in st.session_state:
            _bar = progress_with_cancel(download_slot, "cancel_prepare", cancel_prepare)  # stlite
            csv_payload = await build_csv(
                io.BytesIO(uploaded_file.getvalue()), summary,
                kept_names, selected_loop_cols, cols_to_export, _bar)
            if csv_payload is None:
                st.session_state.pop("_csv_ready_for", None)
                gc.collect()
                download_slot.error(
                    f"The CSV would be larger than {MAX_OUTPUT_MB}MB, more than this "
                    f"browser tab can safely hold. Please select fewer columns or "
                    f"loops, or upload fewer files."
                )
            else:
                st.session_state._csv = (cache_key, csv_payload)
                del csv_payload
        if "_csv" in st.session_state:
            # stlite: preparing can take a while, so people may look away or
            # switch tabs. Make "ready" unmistakable: a message above the button
            # (which otherwise looks much like the Prepare button it replaces)
            # and a tab title that shows it from another tab. The title reverts
            # by itself, as the next run starts with the default title again.
            ready_slot.success(
                f"✅ **Your CSV is ready** ({format_size(len(st.session_state._csv[1]))}). "
                "Click **Download CSV** below to save it."
            )
            st.set_page_config(layout="centered",
                               page_title="✅ CSV ready · Paco")
            download_slot.download_button(
                label="⬇️ Download CSV",
                data=st.session_state._csv[1],
                file_name="all_data.csv",
                mime="text/csv",
                type="primary",
                on_click="ignore",  # stlite: a download needs no rerun
            )

    st.write("")
    st.button("🔄 Start Over", on_click=reset_app, help="Clear all data and start from scratch.")

render_footer()
