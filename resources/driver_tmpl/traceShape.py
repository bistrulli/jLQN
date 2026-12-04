from locust import  LoadTestShape
import subprocess
import math
import os
import numpy as np
from scipy.io import loadmat

# Optional env var WL_TRACE selects the trace: one of these names (resolved next to this script)
# or a file path (.mat with key "tweets", or .csv). Unset/empty -> 2025 behaviour (traceFile argument).
TRACE_NAMES = {
    "twitter": "twitter_20210101_730-24_freq120sec.mat",
    "azure2019": os.path.join("traces", "azure2019.csv"),
    "huawei2023": os.path.join("traces", "huawei2023.csv"),
}

def resolveTraceFile(traceFile):
    choice = os.environ.get("WL_TRACE", "")
    if not choice:
        return traceFile
    if choice in TRACE_NAMES:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), TRACE_NAMES[choice])
    return choice

def loadScale():
    # Optional env var WL_LOAD_SCALE in (0, 1]: users = scale x the users of the rescaled trace (FGCS 2026: par
    # systems whose no-concurrency deployment would exceed the project's CPU quota). Unset/empty -> 1 (2025).
    raw = os.environ.get("WL_LOAD_SCALE", "")
    if not raw:
        return 1.0
    scale = float(raw)
    if not 0 < scale <= 1:
        raise ValueError(f"WL_LOAD_SCALE must be in (0, 1]: {raw}")
    return scale

def loadTrace(traceFile):
    if traceFile.lower().endswith(".csv"):
        # first column, header row skipped (traces/*.csv: one column "requests")
        return np.loadtxt(traceFile, delimiter=",", skiprows=1, usecols=0, ndmin=1)
    return loadmat(f"{traceFile}")["tweets"][0]

class traceShape(LoadTestShape):
    
    lastStage = None
    mod = None
    shift = None
    duration = None
    traceFile = None
    data = None
    
    def __init__(self,mod=500, shift=10, duration=600,traceFile="twitter_20210101_730-24_freq120sec.mat"):
        super().__init__()
        self.mod = mod
        self.shift =  shift
        self.duration = duration
        self.traceFile=resolveTraceFile(traceFile)
        #load trace data (.mat as in 2025, or .csv)
        self.data=loadTrace(self.traceFile)
        self.maxIndex = len(self.data)
        #rescale the trace
        mx = max(self.data)
        mn = min(self.data)
        self.data = [(v - mn)/(mx-mn)*self.mod+self.shift for v in self.data]
        self.scale = loadScale()
        if self.scale != 1.0:
            self.data = [v * self.scale for v in self.data]

    def tick(self):
        run_time = self.get_run_time()
        if run_time <= self.duration:
            if(int(run_time) % 30==0):
                self.users=(self.f(int(run_time)), 1)
            return self.users 
        return None
    
    def f(self,x):
        return self.data[int(x) % self.maxIndex]