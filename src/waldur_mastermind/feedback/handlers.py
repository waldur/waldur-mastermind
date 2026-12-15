def delete_report_screenshot(sender, instance, **kwargs):
    # Django leaves a FileField's file behind when the row goes. The storage
    # is the database, so this rolls back with the delete if it fails.
    if instance.screenshot:
        instance.screenshot.delete(save=False)
