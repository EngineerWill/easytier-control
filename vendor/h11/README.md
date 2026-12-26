# h11

The management-only approval page uses the original [h11 0.16.0 wheel](https://pypi.org/project/h11/0.16.0/#files) to parse HTTP/1.1 requests. It loads this pure Python wheel directly on the Ubuntu server. No pip installation is required.

The wheel SHA-256 is `63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86`. The original MIT license is in [LICENSE.txt](LICENSE.txt). Ordinary client bundles do not include this server dependency.
