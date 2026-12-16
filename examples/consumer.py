import asyncio
import logging
import os

from s2_sdk import S2, SeqNum

logging.basicConfig(level=logging.INFO)
logging.getLogger("s2_sdk").setLevel(
    getattr(logging, os.getenv("S2_LOG_LEVEL", "INFO").upper(), logging.INFO)
)
logger = logging.getLogger(__name__)

BASIN = os.environ["S2_BASIN"]
STREAM = os.environ["S2_STREAM"]


async def main():
    async with S2.from_env() as s2:
        stream = s2[BASIN][STREAM]
        tail = await stream.check_tail()
        logger.info("reading from tail: %s", tail)
        total_num_records = 0
        async with stream.read_session(start=SeqNum(tail.seq_num)) as session:
            async for record in session:
                total_num_records += 1
                logger.info(
                    "read seq_num %d, %d so far", record.seq_num, total_num_records
                )


if __name__ == "__main__":
    asyncio.run(main(), debug=True)
