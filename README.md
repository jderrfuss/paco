# Paco — Basic Data Preprocessing and Collation

**Paco** is a web app for collating [PsychoPy](https://www.psychopy.org/) CSV output
files into a single, analysis-ready spreadsheet. Along the way it can exclude
participants who did not complete the experiment, filter out rows from practice
loops and other routines, and remove columns not needed for further analysis.

🔗 **Live app:** https://paco.streamy.psychology.nottingham.ac.uk/

> Need to also preprocess your data and calculate mean RTs and accuracies?
> Try [Francis](https://francis.streamy.psychology.nottingham.ac.uk/).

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

## Running locally

Paco is a single-file [Streamlit](https://streamlit.io/) app.

```bash
pip install streamlit pandas
streamlit run app.py
```

Then open the URL Streamlit prints (typically http://localhost:8501).

The maximum upload size is configured in `.streamlit/config.toml`
(`maxUploadSize`, in MB).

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
