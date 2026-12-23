"""python -m timmy_core.bridges <name>: serve one app bridge over stdio."""
import sys

from . import load, names

if len(sys.argv) != 2 or sys.argv[1] not in names():
    sys.exit("usage: python -m timmy_core.bridges <" + "|".join(names()) + ">")
load(sys.argv[1]).serve()
