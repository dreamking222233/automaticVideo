**复核通过，原 P1 成片重试问题已修复。**

- [pipeline.py:317](/Volumes/project/automaticVideo/backend/app/pipeline.py:317)：上传后校验云端索引，失败时清除索引并抛出异常。
- [pipeline.py:331](/Volumes/project/automaticVideo/backend/app/pipeline.py:331)：重试时若缺少云端索引，会重新上传，成功后才标记完成。
- [test_retention.py:15](/Volumes/project/automaticVideo/backend/tests/test_retention.py:15)：已覆盖上传失败不误标成功、重试上传成功及过期拒绝上传场景。

仅静态只读审查，未运行测试。
