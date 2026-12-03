"""Package Docker deployment source and required model files from a Git checkout."""

import argparse
from pathlib import Path
from subprocess import check_output
import tarfile


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'dist' / 'licenseplate-maps-production.tar.gz'
REQUIRED_MODELS = {
    'model/weights/detector.pt',
    'model/classify/classify.pt',
    'model/classify/class_map.json',
    'model/ocr/adapter_config.json',
    'model/ocr/adapter_model.safetensors',
}
ROOT_FILES = {
    '.dockerignore', '.env.example', '.gitignore', 'README.md', 'compose.yaml',
    'compose.gpu.yaml', 'compose.ocr-offline.yaml', 'compose.production.yaml',
    'compose.postgres-client.yaml', 'compose.postgres-tls.yaml', 'requirements.txt',
}
PRIVATE_SUFFIXES = {'.pem', '.crt', '.cer', '.key', '.p12', '.pfx', '.sqlite', '.sqlite3', '.db', '.mp4', '.log'}


def deployment_files():
    tracked = check_output(
        ['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z'], cwd=ROOT,
    ).decode('utf-8').split('\0')
    names = REQUIRED_MODELS | ROOT_FILES
    for name in filter(None, tracked):
        path = Path(name)
        if name.startswith(('backend/', 'frontend/', 'docker/', 'model/ocr/')):
            if (path.suffix.lower() not in PRIVATE_SUFFIXES
                    and not any(part in {'.cache', '__pycache__', '.env'} or part.startswith('.env.')
                                for part in path.parts)):
                names.add(name)
    for name in sorted(names):
        path = ROOT / name
        if not path.is_file() or not path.resolve().is_relative_to(ROOT) or path.is_symlink():
            raise SystemExit(f'Missing or invalid deployment file: {name}')
        yield name, path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    output = parser.parse_args().output
    files = list(deployment_files())
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise SystemExit(f'Output already exists: {output}')
    with tarfile.open(output, mode='x:gz') as archive:
        for name, path in files:
            archive.add(path, arcname=name, recursive=False)
    print(f'Packaged {len(files)} files: {output.resolve()}')


if __name__ == '__main__':
    main()
