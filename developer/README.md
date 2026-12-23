
# Updating HTTPLib2

The API comes with a copy of the `httplib2` inside the `shotgun_api3/lib` folder. To update the copy to a more recent version of the API, you can run the `update_httplib2.py` script from the `developer/` directory like this:

    python update_httplib2.py vX.Y.Z

where `vX.Y.Z` is a release found on `httplib2`'s [tags page](https://github.com/httplib2/httplib2/tags).

# Updating Certifi

The API comes with a copy of `certifi` inside the `shotgun_api3/lib` folder. To update the copy to a more recent version of the API, you can run the `update_certifi.py` script from the `developer/` directory like this:

    python update_certifi.py YYYY.MM.DD

where `YYYY.MM.DD` is a release found on `certifi`'s [release page](https://pypi.org/project/certifi/#history).

# Previewing the documentation locally

We build the `docs/` folder with `tk-docs-preview` from [tk-toolchain](https://github.com/shotgunsoftware/tk-toolchain). To preview your docs changes, install `tk-toolchain` locally, then run this from the root of this repository:

    tk-docs-preview


# Release process

## Packaging up new release

1) Update the Changelog in the `HISTORY.rst` file
    - Add bullet points for any changes that have happened since the previous release. This may include changes you did not make so look at the commit history and make sure we don't miss anything. If you notice something was done that wasn't added to the changelog, hunt down that engineer and make them feel guilty for not doing so. This is a required step in making changes to the API.
    - Try and match the language of previous change log messages. We want to keep a consistent voice.
    - Make sure the date of the release matches today. We try and keep this TBD until we're ready to do a release so it's easy to catch that it needs to be updated.
    - Make sure the version number is filled out and correct. We follow semantic versioning.
2) Ensure any changes or additions to public methods are documented
    - Ensure that doc strings are updated in the code itself to work with Sphinx and are correctly formatted.
    - Examples are always good especially if this a new feature or method.
    - Think about a new user to the API trying to figure out how to use the features you're documenting.
3) Update the `__version__` value in `shotgun_api3/shotgun.py` to the version you're releasing. This is the only place the version lives: the package version users get from pip is read from it (see `pyproject.toml`).
4) Commit these changes in master with a commit message like `packaging for the vx.x.x release`.
5) Push master to Github and wait for Azure Pipelines to pass on that commit.
6) Tag that commit with git and push the tag. The tag is named `vx.x.x` to match the version number you're releasing.
    ```
    git checkout master
    git pull
    git tag vx.x.x
    git push origin vx.x.x
    ```
    - Do not create the tag or the release from the GitHub Releases page: that publishes the release before the package is on PyPI. The workflow creates the release once the upload is done.
7) Approve the PyPI upload.
    - The tag starts the "Publish to PyPI" GitHub Actions workflow. It checks the Azure Pipelines result, builds the package, then validates it on every Python version listed in the `pyproject.toml` classifiers, including that its version matches the tag, then waits for approval.
    - A required reviewer of the `pypi` environment approves the run from the Actions tab ("Review deployments").
    - The workflow uploads to PyPI, then creates the GitHub release with the same files.
    - If the tag was a mistake, reject the run instead: nothing reaches PyPI. Delete the tag with `git push --delete origin vx.x.x` and `git tag -d vx.x.x`, then tag the right commit.
8) Update the release notes.
    - Check that the new version is on https://pypi.org/p/shotgun-api3.
    - The GitHub release starts with auto-generated notes. Edit them to add more detailed information regarding the changes in this release. This is a great place to add examples, and reasons for the change!

## Letting the world know
Post a message in the [Pipeline Community channel](https://community.shotgridsoftware.com/c/pipeline).

## Prepare for the Next Dev Cycle
1) Update the `__version__` value in `shotgun_api3/shotgun.py` to the next version number with `.dev` appended to it. For example, `3.0.24.dev`
2) Add a new section to the Changelog in the `HISTORY.rst` file with the next version number and a TBD date
```
    **v3.0.24 - TBD**
       + TBD
```
3) Commit the changes to master with a commit message like `Bump version to v3.0.24.dev`
4) Push master to Github
