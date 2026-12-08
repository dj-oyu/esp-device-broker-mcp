"""One console executable for the broker CLI, stdio adapter and Web Console."""

from esp_device_broker.cli import main


def run() -> None:
    main()


if __name__ == "__main__":
    run()
