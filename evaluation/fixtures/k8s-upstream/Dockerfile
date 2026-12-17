FROM python:3.12-slim-bookworm
WORKDIR /fixture
COPY caller.py /fixture/matched-caller.py
USER 10001
EXPOSE 8080
CMD ["python", "/fixture/matched-caller.py"]
