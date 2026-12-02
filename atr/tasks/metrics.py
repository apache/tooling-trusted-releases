# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

import atr.catalog_site as catalog_site
import atr.db as db
import atr.log as log
import atr.metrics as metrics
import atr.models.args as args
import atr.models.results as results
import atr.tasks as tasks
import atr.tasks.checks as checks


@checks.with_model(args.MetricsReport)
async def report(task_args: args.MetricsReport) -> results.Results | None:
    """Count the metrics, keep the result, and publish it to the catalogue site."""
    # The next run is scheduled first, so a failure here doesn't end the succession
    await tasks.schedule_next(task_args.asf_uid, task_args.next_schedule_seconds, tasks.metrics_report)
    async with db.session() as data:
        result = await metrics.compute(data)
        path = await metrics.save(result)
        # The front page only links to the metrics page once there is one
        if await catalog_site.publish_metrics():
            await catalog_site.regenerate_indexes(data)
    log.info(f"Published metrics report {path.name}")
    return None
