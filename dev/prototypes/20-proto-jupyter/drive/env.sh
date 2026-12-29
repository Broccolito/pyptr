# Source this from the prototype folder with S set to a scratch folder that holds the virtual environment `v313`.
# It keeps every Jupyter and IPython file inside S.
export S="${S:?set S to a scratch folder}" P="${P:-$PWD}"
export PYTHONPATH="$P" PYTHONPYCACHEPREFIX="$S/pyc" PATH="$S/v313/bin:$PATH" PYDEVD_DISABLE_FILE_VALIDATION=1
export JUPYTER_CONFIG_DIR="$S/jp/config" JUPYTER_DATA_DIR="$S/jp/data" JUPYTER_RUNTIME_DIR="$S/jp/run"
export IPYTHONDIR="$S/jp/ipython" MPLCONFIGDIR="$S/jp/mpl"
