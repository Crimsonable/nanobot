"""Bucket Pod entry point; the driver owns the engine subprocess."""
import json
import logging
import os

import uvicorn

from agent_backend.config import BucketConfig
from agent_adapter.server import create_app


def main():
    logging.basicConfig(level=logging.INFO)
    config = BucketConfig.model_validate(json.loads(os.environ["MANAGED_BUCKET"]))
    token = os.environ["ADAPTER_TOKEN"]
    uvicorn.run(create_app(config, token), host="0.0.0.0", port=config.adapter.port,
                log_level="info", access_log=False)


if __name__ == "__main__":
    main()
