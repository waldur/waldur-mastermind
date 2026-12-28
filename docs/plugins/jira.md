# JIRA plugin

## Configuration

These are runtime settings: staff change them in **Administration**, and a
deployment sets them from a YAML file with `waldur override_settings FILE`.

1. Select the backend, for Jira and Service Desk alike:

    ``` yaml
    WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE: atlassian
    ```

2. Set the server URL and the credentials Waldur connects with:

    ``` yaml
    ATLASSIAN_API_URL: <server URL>
    ATLASSIAN_USERNAME: <Atlassian user username>
    ATLASSIAN_PASSWORD: <Atlassian user password>
    ```

3. Set the project:

    ``` yaml
    ATLASSIAN_PROJECT_ID: <project key>
    ```

4. Make sure that the project's issues have the fields Waldur fills in. The
    default field names can be changed:

    ``` yaml
    ATLASSIAN_IMPACT_FIELD: <issue impact field name>
    ATLASSIAN_REPORTER_FIELD: <issue reporter field name>
    ATLASSIAN_CALLER_FIELD: <issue caller field name>
    ```

## Web hook installation

It's possible to track updates of JIRA issues and apply them to Waldur
immediately.

An instruction of JIRA configuration can be found at
<https://developer.atlassian.com/jiradev/jira-apis/webhooks>

Step by step guide:

1. Log in to JIRA as administrator

2. Click on a cogwheel in the upper right corner and pick 'System'.

3. Scroll down to the lower left corner and find a "WebHook" option under the Advanced tab.

4. Now click on "Create a Web Hook" You will be presented with a web
    hook creation view. There are only 3 mandatory fields - Name, Status and URL.

    4.1 Name your hook

    4.2 Select whether you want to enable it. It can be disabled at any
    moment from to the same menu.

    4.3 Configure a URL to send a POST request to. For instance:
    <https://waldur.example.com/api/support-jira-webhook/> It is not needed
    to add any additional fields to request.

    *Note: In case of VirtualBox localhost usually is 10.0.2.2. So the
    complete URL will be next:
    `http://10.0.2.2:8000/api/support-jira-webhook/*`

    4.4 Add a description.

    4.5 Please make sure you've picked 'created, updated and deleted' actions under 'Events' section. No need to to check Comments events, they will be synced by the issue triggers.

    4.6 Save configuration.
