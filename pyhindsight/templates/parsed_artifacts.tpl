<div class="results-artifacts-container">
    <div class="header-box">Parsed Artifacts</div>
    <div class="selection-box">
         <center>
         % # The whole run first, then each profile on its own if there is more than one.
         % described = artifact_status_descriptions if defined('artifact_status_descriptions') else {}
         % views = [{'name': 'All profiles', 'version': display_version, 'display': artifacts_display,
         %           'counts': artifacts_counts, 'described': described}]
         % profile_views = profile_artifact_views if defined('profile_artifact_views') else []
         % if len(profile_views) > 1:
         %   views.extend(profile_views)
         <script>
         function showArtifactView(selected) {
             document.querySelectorAll('.artifact-view').forEach(function (view, index) {
                 view.hidden = index !== selected;
             });
         }
         </script>
         <select id="artifact-view-select" aria-label="Profile" autocomplete="off" style="width:100%"
                 onchange="showArtifactView(this.selectedIndex)">
         %   for view in views:
            <option title="{{view['name']}}">{{view['name']}}</option>
         %   end
         </select>
         % end
         % def cell(view, key):
         %     # A count of 0 means "parsed, found nothing". Anything else -- failed,
         %     # skipped, or parsed-but-incomplete -- says so instead of showing a bare
         %     # number that reads as a complete result.
         %     count = view['counts'].get(key)
         %     detail = view['described'].get(key)
         %     if detail and count is None:
         %         return detail
         %     end
         %     if detail:
         %         return '{} ({})'.format(count, detail)
         %     end
         %     return 0 if count is None else count
         % end
         % for index, view in enumerate(views):
         <table width=100% class="artifact-view"{{!' hidden' if index else ''}}>
            <tr class="results-row">
                <td align="right">Detected version:</td>
                <td align="right">{{view['version']}}</td>
                <td width=4px></td>
            </tr>
         % display_items = list(view['display'].keys())
         % display_order = ['Archived History', 'History', 'History_downloads', 'Cache', 'Application Cache', 'Media Cache', 'GPUCache', 'Cookies', 'Local Storage', 'Bookmarks', 'Autofill', 'Login Data', 'Preferences', 'Extensions', 'Extension Cookies' ]
         % while len(display_order) > 0:
         %   if display_order[0] in display_items:
            <tr class="results-row">
                <td align="right">{{view['display'][display_order[0]]}}:</td>
                <td align="right">{{cell(view, display_order[0])}}</td>
                <td width=4px></td>

            </tr>
         %       display_items.remove(display_order[0])
         %   end
         %   display_order.pop(0)
         % end

         % for artifact in display_items:
            <tr class="results-row">
                <td align="right">{{view['display'][artifact]}}:</td>
                <td align="right">{{cell(view, artifact)}}</td>
                <td width=4px></td>
            </tr>
         % end
         </table>
         % end
         </center>
    </div>
</div>