"""Setup check: one Cognee remember + recall round trip.

Run from the repo root:  python -m scripts.check_cognee
If this fails, the error usually names the LLM key or provider Cognee expects.
"""
import asyncio

from dotenv import load_dotenv

load_dotenv()


async def main():
    import cognee

    await cognee.remember(
        "Reviewer note on case 17: for ap-billing@acme-supply.com, 'my last order' meant order 1042."
    )
    result = await cognee.recall("Which order did ap-billing@acme-supply.com mean by 'my last order'?")
    print("recall result:", result)


if __name__ == "__main__":
    asyncio.run(main())
