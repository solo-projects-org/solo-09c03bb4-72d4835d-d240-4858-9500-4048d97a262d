"""Gunicorn entry point used by the Docker image."""

from app import create_app

app = create_app()
