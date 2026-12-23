from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("gifts", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="speakergift",
            name="destination",
            field=models.CharField(
                blank=True,
                default="",
                help_text="Stellar address the sender was asked to pay when the intent was created.",
                max_length=56,
            ),
        ),
    ]
