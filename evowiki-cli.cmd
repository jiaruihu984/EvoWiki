@rem EvoWiki command line, e.g. .\evowiki-cli up, status, down, doctor, backup, uninstall
@uv run --isolated --no-project --with python-dotenv==1.2.4 python "%~dp0scripts\evowiki_run.py" %*
