# source me: keeps every Jupyter and IPython file inside the scratch directory
export S=scratch/20-proto-jupyter P=dev/prototypes/20-proto-jupyter PYTHONPATH=dev/prototypes/20-proto-jupyter PYTHONPYCACHEPREFIX=$S/pyc
export JUPYTER_CONFIG_DIR=$S/jp/config JUPYTER_DATA_DIR=$S/jp/data JUPYTER_RUNTIME_DIR=$S/jp/run IPYTHONDIR=$S/jp/ipython MPLCONFIGDIR=$S/jp/mpl
export PYDEVD_DISABLE_FILE_VALIDATION=1 PATH=$S/v313/bin:$PATH
