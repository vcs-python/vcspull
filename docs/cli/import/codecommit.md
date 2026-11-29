(cli-import-codecommit)=

# vcspull import codecommit

Import repositories from
[AWS CodeCommit](https://aws.amazon.com/codecommit/).

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: import codecommit
```

## Usage

`vcspull import codecommit` (aliases `cc` and `aws`) does not require a target
argument. Use `--region` and `--profile` to select the AWS environment:

```console
$ vcspull import codecommit \
    --workspace ~/code/ \
    --region us-east-1 \
    --profile work
```

Pass an optional `TARGET` substring to import only repositories whose names
contain that string:

```console
$ vcspull import cc billing \
    --workspace ~/code/ \
    --region us-east-1
```

## Authentication

- **Auth**: [AWS CLI](https://aws.amazon.com/cli/) credentials
  (`aws configure`) — no token env var
- **CLI args**: `--region`, `--profile`
- **[IAM](https://aws.amazon.com/iam/) permissions required**:
  - `codecommit:ListRepositories` (resource: `*`)
  - `codecommit:BatchGetRepositories` (resource: repo ARNs or `*`)
- **Dependency**: AWS CLI must be installed (`pip install awscli`)

Configure your AWS credentials:

```console
$ aws configure
```

Then import:

```console
$ vcspull import codecommit \
    --workspace ~/code/ \
    --region us-east-1
```
