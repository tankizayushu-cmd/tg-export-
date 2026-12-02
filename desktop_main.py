from multiprocessing import freeze_support

if __name__ == "__main__":
    freeze_support()
    from tg_export.desktop.gui import main
    main()
