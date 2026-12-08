from django.db import migrations, models


def migrate_comment_direction(apps, schema_editor):
    syncs = apps.get_model("db", "AsanaProjectSync").objects.using(schema_editor.connection.alias)
    syncs.filter(sync_comments=False).update(comment_sync_direction="off")


def restore_sync_comments(apps, schema_editor):
    syncs = apps.get_model("db", "AsanaProjectSync").objects.using(schema_editor.connection.alias)
    syncs.filter(comment_sync_direction="off").update(sync_comments=False)


class Migration(migrations.Migration):
    dependencies = [
        ("db", "0192_slack_agent_job_web_origin"),
    ]

    operations = [
        migrations.AddField(
            model_name="asanaprojectsync",
            name="comment_sync_direction",
            field=models.CharField(
                choices=[("both", "Both ways"), ("asana_to_plane", "Asana to Plane only"), ("off", "Off")],
                default="both",
                max_length=20,
            ),
        ),
        migrations.RunPython(migrate_comment_direction, restore_sync_comments),
        migrations.RemoveField(model_name="asanaprojectsync", name="sync_comments"),
    ]
