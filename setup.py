from setuptools import setup, find_packages

setup(
    name="spice_ev",
    version="1.1.0",
    description="Simulation Program for Individual Charging Events of Electric Vehicles.",
    url="https://github.com/rl-institut/spice_ev",
    author="Reiner Lemoine Institut",
    author_email='info@rl-institut.de',
    license="MIT",
    packages=find_packages(),
    package_data={},
    # core needs only the standard library, everything else is optional
    extras_require={
        "plot": ["matplotlib"],
        "oemof": ["oemof.solph", "pandas"],
        "all": ["matplotlib", "oemof.solph", "pandas"],
    },
)
