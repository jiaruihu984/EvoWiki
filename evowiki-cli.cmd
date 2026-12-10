@rem EvoWiki command line, e.g. .\evowiki-cli up, status, down, update, doctor, backup, uninstall
@rem The exit is on the same parsed line: update may replace this file while it runs.
@uv run --isolated --no-project --with python-dotenv==1.2.4 python "%~dp0scripts\evowiki_run.py" %* & call exit /b %%errorlevel%%
