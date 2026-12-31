"""Local entry point: uv run python main.py."""

if __name__ == "__main__":
    try:
        import uvicorn

        from app.config import Settings

        settings = Settings.load()
        from app.application import create_app
    except ImportError as exc:
        raise SystemExit(f"核心依赖缺失：{exc}\n请运行 uv run --no-project python scripts/install_dependencies.py")
    except ValueError as exc:
        raise SystemExit(f"请检查 .env 或环境变量：{exc}")

    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, proxy_headers=False)
