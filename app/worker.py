"""Background worker: runs due jobs forever. Run several copies to scale; SKIP LOCKED keeps them apart."""
import logging
import time

from . import db, jobs
from .pipeline import HANDLERS

logging.basicConfig(level=logging.INFO, format="%(asctime)s worker %(message)s")


def main():
    db.init()
    logging.info("worker started")
    while True:
        if not jobs.run_one(HANDLERS):
            time.sleep(1)   # nothing due: check again in a second


if __name__ == "__main__":
    main()
