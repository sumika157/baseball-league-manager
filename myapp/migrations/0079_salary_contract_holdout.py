"""年俸の契約に保留の印を足す（#40 K1c-1・#395）。

契約更改で選手が保留し、提示と希望の中間で妥結した契約に立てる。既存の契約はすべて保留していない（既定 False）ので、
backfill は無い。
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('myapp', '0078_workspace_invitation'),
    ]

    operations = [
        migrations.AddField(
            model_name='pennantsalarycontract',
            name='holdout',
            field=models.BooleanField(default=False, verbose_name='保留'),
        ),
    ]
