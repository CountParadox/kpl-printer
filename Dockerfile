FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml README.md /src/
COPY kpl_printer /src/kpl_printer
RUN pip install --no-cache-dir /src
EXPOSE 9100 9101 8631
# docker run --device /dev/usb/lp0 -v ./kpl-printer.toml:/etc/kpl-printer.toml:ro ...
ENTRYPOINT ["kplprint"]
CMD ["serve"]
