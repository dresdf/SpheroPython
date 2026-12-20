import argparse

from droidsapp.gui import run


def main():
    """Read the command line and open the app; ``--sim`` selects simulated droids."""
    parser = argparse.ArgumentParser(prog='droidsapp', description='Control a Sphero R2-D2, R2-Q5 or BB-9E over Bluetooth.')
    parser.add_argument('--sim', action='store_true', help='use simulated droids instead of Bluetooth')
    run(simulate=parser.parse_args().sim)


if __name__ == '__main__':
    main()
