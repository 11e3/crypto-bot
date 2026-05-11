"""Twitter posting via OAuth 1.0a.

Twitter v2 still requires v1.1 endpoints for media upload, so we use
tweepy (handles signing + multipart). Requires `[twitter]` extras.
"""

import logging
import os
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("vbo")

_REQUIRED_KEYS = (
    "TWITTER_API_KEY",
    "TWITTER_API_SECRET",
    "TWITTER_ACCESS_TOKEN",
    "TWITTER_ACCESS_SECRET",
)


@dataclass(frozen=True)
class TwitterCreds:
    """OAuth 1.0a user-context credentials."""

    api_key: str
    api_secret: str
    access_token: str
    access_secret: str

    @classmethod
    def from_env(cls) -> "TwitterCreds":
        missing = [k for k in _REQUIRED_KEYS if not os.getenv(k)]
        if missing:
            raise RuntimeError(f"Missing Twitter credentials in env: {missing}")
        return cls(
            api_key=os.environ["TWITTER_API_KEY"],
            api_secret=os.environ["TWITTER_API_SECRET"],
            access_token=os.environ["TWITTER_ACCESS_TOKEN"],
            access_secret=os.environ["TWITTER_ACCESS_SECRET"],
        )


def post_tweet(text: str, image: Path | None, creds: TwitterCreds) -> str:
    """Post a tweet with optional image attachment. Returns tweet id."""
    import tweepy  # lazy import: tweepy is in [twitter] extras

    auth = tweepy.OAuth1UserHandler(
        creds.api_key,
        creds.api_secret,
        creds.access_token,
        creds.access_secret,
    )
    v1 = tweepy.API(auth)
    v2 = tweepy.Client(
        consumer_key=creds.api_key,
        consumer_secret=creds.api_secret,
        access_token=creds.access_token,
        access_token_secret=creds.access_secret,
    )

    media_ids: list[str] | None = None
    if image is not None:
        media = v1.media_upload(filename=str(image))
        media_ids = [media.media_id_string]

    resp = v2.create_tweet(text=text, media_ids=media_ids)
    tweet_id = str(resp.data["id"])
    log.info(f"Tweet posted: id={tweet_id}")
    return tweet_id
