# A tiny source-built app (qualification fixture). VERSION changes in the
# update_service scenario, so its image changes with every pushed commit.
FROM python:3.12-slim
WORKDIR /app
COPY server.py VERSION ./
EXPOSE 8000
CMD ["python", "-u", "server.py"]
