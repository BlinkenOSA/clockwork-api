from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('audit_log', '0005_alter_auditlog_options'),
    ]

    operations = [
        migrations.AlterField(
            model_name='auditlog',
            name='action',
            field=models.CharField(
                choices=[
                    ('CREATE', 'Create'),
                    ('UPDATE', 'Update'),
                    ('DELETE', 'Delete'),
                    ('CLONE', 'Create (Clone)'),
                    ('PUBLISH', 'Publish'),
                    ('UNPUBLISH', 'Unpublish'),
                ],
                db_index=True,
                max_length=10,
            ),
        ),
    ]
