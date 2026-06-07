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
import zipfile
import io
import os
import re
import sqlite3
import datetime
import hashlib
from collections import Counter

# ==========================================
# 1. HELPER FUNCTIONS
# ==========================================

# Resolve the DB next to this script, not the current working directory.
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'visits.db')

def track_visit():
    """Records a visit once per session. Best-effort: never disrupts the app."""
    # Exit immediately on later reruns to avoid needless DB I/O.
    if 'has_visited' in st.session_state:
        return

    # Attempt the write at most once per session. Set the flag up front so a
    # locked or unwritable DB cannot cause a crash or a per-rerun retry storm.
    st.session_state.has_visited = True

    try:
        conn = sqlite3.connect(DB_PATH, timeout=5.0)
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('CREATE TABLE IF NOT EXISTS visits (timestamp TEXT)')
            timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute('INSERT INTO visits VALUES (?)', (timestamp,))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass  # analytics must never break the page

def load_data_paco(uploaded_file):
    """
    Handles Zip uploads, merges CSVs as strings (to mimic R's cols(.default="c")), 
    drops empty/1-row files, and adds file_name column with zip-bomb protection.
    """
    all_dfs = []
    MAX_FILE_MB = 50
    MAX_TOTAL_MB = 500           # uncompressed zip-bomb / OOM guard (~7.5GB VM, shared with Francis)
    MAX_OUTPUT_MB = 1000         # cap on in-RAM frame footprint (pre- and post-concat)
    MAX_SINGLE_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
    MAX_TOTAL_BYTES = MAX_TOTAL_MB * 1024 * 1024
    MAX_OUTPUT_BYTES = MAX_OUTPUT_MB * 1024 * 1024

    total_files = 0
    discarded_files = 0
    running_mem_bytes = 0        # estimated RAM used by frames collected so far

    # Streamlit reuses the upload buffer across reruns; rewind defensively so a
    # prior read can never leave us positioned mid-stream.
    try:
        uploaded_file.seek(0)
    except Exception:
        pass

    try:
        with zipfile.ZipFile(uploaded_file) as z:
            total_uncompressed_size = 0
            for filename in z.namelist():
                if filename.lower().endswith('.csv') and not filename.startswith('__MACOSX'):
                    total_files += 1
                    
                    # 1. Fast Metadata Check
                    info = z.getinfo(filename)
                    if info.file_size > MAX_SINGLE_FILE_BYTES:
                        st.warning(f"Skipped '{filename}': Header claims it exceeds {MAX_FILE_MB}MB.")
                        discarded_files += 1
                        continue
                    
                    # 2. Robust Stream Check. Read the member defensively: an
                    # encrypted entry raises RuntimeError and a bad-CRC entry
                    # raises BadZipFile mid-read. Handle both per file so a single
                    # bad member is skipped rather than crashing the page or
                    # aborting the whole upload (the outer handler only covers a
                    # ZIP that is broken at the archive level).
                    try:
                        with z.open(filename) as f:
                            raw_bytes = f.read(MAX_SINGLE_FILE_BYTES + 1)
                    except Exception:
                        st.warning(f"Skipped '{filename}': could not be read (encrypted or corrupt).")
                        discarded_files += 1
                        continue

                    if len(raw_bytes) > MAX_SINGLE_FILE_BYTES:
                        st.warning(f"Skipped '{filename}': Actual size exceeds {MAX_FILE_MB}MB.")
                        discarded_files += 1
                        continue

                    total_uncompressed_size += len(raw_bytes)
                    if total_uncompressed_size > MAX_TOTAL_BYTES:
                        # Refuse outright rather than return a silently truncated dataset.
                        st.error(
                            f"Upload rejected: total uncompressed data exceeds the "
                            f"{MAX_TOTAL_MB}MB limit. Please upload a smaller ZIP."
                        )
                        return None, total_files, discarded_files, 'file_name'

                    try:
                        # Read all columns as string to match Paco's original behavior
                        df = pd.read_csv(io.BytesIO(raw_bytes), dtype=str)

                        # Discard empty files or files with a single row
                        if len(df) <= 1:
                            discarded_files += 1
                            continue

                        # Defer naming until all files are read so we can detect
                        # basename collisions across subfolders (resolved below).
                        all_dfs.append((filename, df))

                        # dtype=str makes every cell a Python str object, so a
                        # few hundred MB of raw CSV can expand to several GB in
                        # RAM. Track the running footprint and reject BEFORE that
                        # can OOM the box; the post-concat check below cannot fire
                        # until the memory has already been allocated.
                        running_mem_bytes += int(df.memory_usage(deep=True).sum())
                        if running_mem_bytes > MAX_OUTPUT_BYTES:
                            st.error(
                                f"Upload rejected: the collated data would exceed "
                                f"~{MAX_OUTPUT_MB}MB in memory. Please upload less data "
                                f"or fewer files."
                            )
                            return None, total_files, discarded_files, 'file_name'
                    except Exception:
                        discarded_files += 1
                        continue
    except zipfile.BadZipFile:
        st.error("The uploaded file is not a valid ZIP archive.")
        return None, 0, 0, 'file_name'

    if not all_dfs:
        st.error(
            "No usable CSV files were found in the ZIP "
            "(all were empty, too short, unreadable, or oversized)."
        )
        return None, total_files, discarded_files, 'file_name'

    # Pick the name for Paco's bookkeeping column. Normally 'file_name', but if a
    # CSV already has its own 'file_name' column we must not clobber it, so fall
    # back to 'file_name_paco' (then _1, _2, ...). The chosen name is used across
    # the whole dataset and threaded downstream so there is one coherent
    # identifier column; the user's original 'file_name' survives as plain data.
    existing_cols = set().union(*(df.columns for _, df in all_dfs))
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
    basenames = [os.path.splitext(os.path.basename(p))[0] for p, _ in all_dfs]
    collided = {b for b, n in Counter(basenames).items() if n > 1}
    for (path, df), base in zip(all_dfs, basenames):
        if base in collided:
            parent = os.path.basename(os.path.dirname(path))
            name = f"{parent}/{base}" if parent else base
        else:
            name = base
        df.insert(0, name_col, name)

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

    full_df = pd.concat([df for _, df in all_dfs], ignore_index=True)

    # Secondary guard: heterogeneous column sets make concat union into a wide,
    # NaN-filled frame that can be larger than the sum of its inputs (which the
    # running pre-concat check above measures), so re-check the concatenated size.
    output_mb = full_df.memory_usage(deep=True).sum() / (1024 * 1024)
    if output_mb > MAX_OUTPUT_MB:
        st.error(
            f"Upload rejected: the collated dataset would use ~{output_mb:.0f}MB "
            f"of memory (limit {MAX_OUTPUT_MB}MB), likely due to many CSVs with "
            f"non-overlapping columns."
        )
        return None, total_files, discarded_files, 'file_name'

    return full_df, total_files, discarded_files, name_col

def reset_app():
    """Clears relevant session state to start fresh and forces the uploader to reset."""
    # 1. Increment the uploader key to force Streamlit to render a completely empty uploader
    if 'uploader_key' in st.session_state:
        st.session_state.uploader_key += 1
        
    # 2. Delete the data variables and the Step 2-4 toggles (but leave the
    #    visit tracker and the privacy confirmation alone). The toggles are
    #    cleared explicitly so the reset doesn't depend on st.stop() pruning
    #    unrendered widget state.
    keys_to_clear = [
        'df_raw', 'total_files', 'discarded_files', 'last_uploaded', 'name_col',
        'enable_step2', 'enable_step3', 'enable_step4',
        'include_loop_cols', 'include_started_stopped',
    ]
    for key in keys_to_clear:
        if key in st.session_state:
            del st.session_state[key]

    # 3. Clear all checkbox states from Step 4
    for key in list(st.session_state.keys()):
        if key.startswith("cb_"):
            del st.session_state[key]


@st.cache_data(max_entries=1, show_spinner=False)
def build_csv(_df_final, cache_key):
    """Serialize the export frame to CSV bytes.

    `_df_final` is excluded from cache hashing (leading underscore); `cache_key`
    is the cheap signature that actually determines the output, so the CSV is
    only re-serialized when the selection changes rather than on every rerun.
    utf-8-sig adds a BOM so Excel reads non-ASCII characters correctly.
    """
    return _df_final.to_csv(index=False, na_rep='').encode('utf-8-sig')


# ==========================================
# 2. UI & APP SETUP
# ==========================================
st.set_page_config(layout="centered", page_title="Paco - Basic Data Preprocessing and Collation")

# Initialize the uploader key if it doesn't exist yet
if 'uploader_key' not in st.session_state:
    st.session_state.uploader_key = 0

# Track the visit silently
track_visit()

st.markdown(
    '<h1 style="color:#FF4B4B;font-size:4.2rem;margin-bottom:0;line-height:1.1;'
    'font-family:\'Source Sans\',sans-serif;font-weight:600;">Paco</h1>',
    unsafe_allow_html=True
)
st.markdown("## Basic Data Preprocessing and Collation")

st.markdown("""
Paco is a web app for collating PsychoPy CSV output files into a single, analysis-ready spreadsheet. Along the way, it can exclude participants who did not complete the experiment, filter out rows from practice loops and other routines, and remove columns not needed for further analysis. 

Need to also preprocess your data and calculate mean RTs and accuracies? Try [Francis](https://francis.streamy.psychology.nottingham.ac.uk/).

#### How to Cite
            
If you use this app for your research or coursework, please cite it as follows: 
Derrfuss, J. (2026). *Paco: Basic data preprocessing and collation* [Computer software]. https://paco.streamy.psychology.nottingham.ac.uk/

#### Contact & Feedback
            
If you encounter any issues or have suggestions for improvement, please contact Jan ([email](mailto:jan.derrfuss@nottingham.ac.uk)).

#### Source Code

Paco is free software (AGPL-3.0). The source code is available on [GitHub](https://github.com/jderrfuss/paco).

""")
st.markdown("---")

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

st.warning(
    "🔒 **Privacy Notice:** You are responsible for "
    "the data you upload. Please ensure your files do not contain unanonymised personal data "
    "(e.g., names or email addresses). Any uploaded data will be automatically "
    "deleted from the server after you close the browser tab running Paco."
)

privacy_confirmed = st.checkbox("I confirm that my files contain no unanonymised personal data.")

if privacy_confirmed:
    # Notice the dynamic key using the session state variable
    uploaded_file = st.file_uploader(
        "Choose a zip file", type=['zip'], 
        label_visibility="collapsed",
        key=f"uploader_{st.session_state.uploader_key}"
    )
else:
    uploaded_file = None

# Stop execution if no file is uploaded yet
if uploaded_file is None:
    if not privacy_confirmed:
        st.info("👆 Please confirm the privacy statement above to enable file upload.")
    else:
        st.info("👆 Please upload your ZIP data to begin.")
    st.stop()

# Load data into session state only once per upload. Key on a content hash, not
# (name, size): two different files can share a name AND a byte size (e.g. two
# PsychoPy exports differing in only a few cells), which would otherwise both
# defeat this reparse guard and collide in the global build_csv cache below,
# serving one session's data to another.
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
# not re-parsed on every rerun. Gating on a missing df_raw instead would do
# exactly that, since a failed parse clears df_raw but leaves last_uploaded set.
if st.session_state.get("last_uploaded") != upload_sig:
    # A genuinely different file just arrived. Drop the Step 4 checkbox state from
    # the previous upload so column selections can't silently carry over onto
    # same-named columns in the new dataset (without this they only clear on
    # "Start Over"). reset_app() does the same on an explicit reset.
    for _k in [k for k in st.session_state if k.startswith("cb_")]:
        del st.session_state[_k]

    if file_bytes is None:
        file_bytes = uploaded_file.getvalue()
    with st.spinner("Processing files..."):
        df_raw, tot_files, disc_files, name_col = load_data_paco(io.BytesIO(file_bytes))

    # Record the upload regardless of outcome so a failed file isn't reparsed
    # on every rerun.
    st.session_state.last_uploaded = upload_sig

    if df_raw is not None:
        st.session_state.df_raw = df_raw
        st.session_state.total_files = tot_files
        st.session_state.discarded_files = disc_files
        st.session_state.name_col = name_col
    else:
        # New upload produced no usable data: drop any dataset from a prior file
        # so stale results can't linger on screen.
        for _k in ("df_raw", "total_files", "discarded_files", "name_col"):
            st.session_state.pop(_k, None)

if "df_raw" in st.session_state and st.session_state.df_raw is not None:
    df = st.session_state.df_raw
    # Paco's filename column ('file_name', or a fallback if the data already had
    # a 'file_name' column). Used everywhere the bookkeeping column is referenced.
    name_col = st.session_state.get("name_col", "file_name")
    st.success(
        f"{st.session_state.total_files} CSV files were found. "
        f"{st.session_state.discarded_files} files were discarded (empty, too short, oversized, or unreadable). "
        f"{st.session_state.total_files - st.session_state.discarded_files} files were retained for further analysis."
    )
    st.info(f"The dataset contains **{len(df)}** rows and **{len(df.columns)}** columns.")
    
    st.markdown("---")

    # Step 2: Row Filter
    st.header("Step 2: Filter Files by Minimum Number of Rows")
    st.markdown("""
    Exclude files with fewer than the specified number of rows. The count includes the header row, matching the last row number shown in Excel. 
    If completed experiments have a specific number of rows, this option can be used to exclude participants who did not finish the experiment. 
    """)
    enable_step2 = st.checkbox("Enable filtering by minimum number of rows", key="enable_step2")
    
    # Alias rather than copy: nothing below mutates the frame in place, so we
    # avoid duplicating a potentially large dataset on every rerun.
    df_step2 = df
    min_rows = 0
    if enable_step2:
        min_rows = st.number_input("Minimum number of rows per file:", value=0, min_value=0, step=1)
        
        initial_files = df_step2[name_col].nunique()
        file_counts = df_step2[name_col].value_counts() + 1
        valid_files = file_counts[file_counts >= min_rows].index

        df_step2 = df_step2[df_step2[name_col].isin(valid_files)]
        retained_files = df_step2[name_col].nunique()
        removed_files = initial_files - retained_files
        
        st.caption(f"**{len(df_step2)}** rows retained after filtering. **{removed_files}** files were removed.")
    
    st.markdown("---")

    # Step 3: Loop Selection
    st.header("Step 3: Select Main Loop(s)")
    st.markdown("""
    Select the loop(s) corresponding to your main experiment. 
    This option can be used to select the main trials loop, removing data from all other loops and routines.
    """)
    enable_step3 = st.checkbox("Enable loop selection", key="enable_step3")
    
    df_step3 = df_step2
    selected_loops = []
    if enable_step3:
        suffix = '.thisN'
        loop_cols = [c for c in df_step3.columns if c.endswith(suffix)]
        # Map display name -> real column so we never reconstruct (and risk
        # mismatching) a column name from a stripped label.
        loop_lookup = {c[:-len(suffix)]: c for c in loop_cols}
        
        selected_loops = st.multiselect("Select loop(s) to retain:", list(loop_lookup.keys()))
        
        if selected_loops:
            # Create a boolean mask starting with all False
            mask = pd.Series(False, index=df_step3.index)
            for loop in selected_loops:
                # Keep row if ANY of the selected loops are not NA (OR logic)
                mask = mask | df_step3[loop_lookup[loop]].notna()
            
            df_step3 = df_step3[mask]
            st.caption(f"**{len(df_step3)}** rows retained after loop filtering.")
            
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
        
        all_avail_cols = set(df_step3.columns) - {name_col}
        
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
        final_cols = sorted(list(set(df_step3.columns) - {name_col}))
    
    st.markdown("---")
    
    # ------------------------------------------
    # Output Preparation
    # ------------------------------------------
    st.header("Download Data")
    
    cols_to_export = [name_col] + final_cols
    cols_to_export = [c for c in cols_to_export if c in df_step3.columns]
    
    df_final = df_step3[cols_to_export]
    
    if enable_step4 and not final_cols:
        st.info("Select at least one column in Step 4 to include in the download.")

    # Cheap signature of everything that determines the output, so the CSV is
    # only re-serialized when the selection actually changes (see build_csv).
    cache_key = (
        st.session_state.get("last_uploaded"),
        enable_step2, min_rows,
        enable_step3, tuple(selected_loops),
        tuple(cols_to_export),
    )
    csv_payload = build_csv(df_final, cache_key)
    
    st.download_button(
        label="⬇️ Download CSV",
        data=csv_payload,
        file_name="all_data.csv",
        mime="text/csv",
        type="primary"
    )
    
    st.write("")
    st.button("🔄 Start Over", on_click=reset_app, help="Clear all data and start from scratch.")